"""Journal one-shot HP events and group completed document pages durably.

Only fresh button events start physical scans. The document idle timer performs
OCR/naming/PDF publication only; it never replays scans or Lexware uploads.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path

from hp_walkup import WalkupListener
from lexware_bridge_client import BridgeError


DESTINATIONS = {"documents": "HA Dokumente", "lexware": "HA Lexware"}
INTERRUPTED = "App wurde während des Auftrags beendet. Status prüfen; keine automatische Wiederholung."
REVIEW = "Dokumentenscan nicht abgeschlossen. Entwurf in Dokumente prüfen; kein Rescan."
MANUAL = "Automatischer Abschluss wurde zur manuellen Bearbeitung angehalten."


class HPPanel:
    def __init__(self, state, printer_url, lexware_client, *, listener_factory=WalkupListener,
                 idle_seconds=60, clock=time.time):
        self.state = state
        self.lexware = lexware_client
        self.idle_seconds = float(idle_seconds)
        if not 0 < self.idle_seconds <= 3600:
            raise ValueError("Invalid document idle timeout")
        self.clock = clock
        self._tasks = set()
        self._finalizers = {}
        self._timer_task = None
        self._wake = asyncio.Event()
        self._stopping = False
        self._lexware_health = {"reachable": False, "ready": False, "busy": None, "error": None}
        state.db.executescript("""
          CREATE TABLE IF NOT EXISTS panel_events(
            request_id TEXT PRIMARY KEY, target TEXT NOT NULL, status TEXT NOT NULL,
            job_id TEXT, error TEXT, created REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS panel_document_sessions(
            job_id TEXT PRIMARY KEY, phase TEXT NOT NULL, deadline REAL,
            error TEXT, updated REAL NOT NULL);
        """)
        state.db.execute("UPDATE panel_events SET status='interrupted',error=? "
                         "WHERE status IN ('accepted','running')", (INTERRUPTED,))
        # An interrupted page is never assumed to have completed. Existing
        # pages remain available for review, not silently published as complete.
        state.db.execute("UPDATE panel_document_sessions SET phase='needs_review',deadline=NULL,error=?,updated=? "
                         "WHERE phase='scanning'", (REVIEW, self.clock()))
        self._reconcile_saved_locked()
        state.db.commit()
        self.listener = listener_factory(printer_url, DESTINATIONS, self.callback,
                                        state_path=Path(state.data) / "hp_walkup.json")

    def _track(self, coroutine, name, *, finalizer=None):
        task = asyncio.create_task(coroutine, name=name)
        self._tasks.add(task)
        self.state.tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(self.state.tasks.discard)
        if finalizer is not None:
            self._finalizers[finalizer] = task
            task.add_done_callback(lambda done: self._finalizers.pop(finalizer, None))
        return task

    def _ensure_timer(self):
        if self._stopping or self._timer_task is not None:
            return
        self._timer_task = asyncio.create_task(self._timer(), name="hp-document-idle")
        self.state.tasks.add(self._timer_task)
        self._timer_task.add_done_callback(self.state.tasks.discard)

    async def start(self):
        self._stopping = False
        self._ensure_timer()
        self._wake.set()
        try:
            await self._preflight("documents")
        except BridgeError:
            pass  # Connecting never starts a scan; readiness remains visible.
        await self.listener.start()

    async def stop(self):
        self._stopping = True
        await self.listener.stop()
        if self._timer_task is not None:
            self._timer_task.cancel()
            await asyncio.gather(self._timer_task, return_exceptions=True)
            self._timer_task = None
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _session(self):
        return self.state.db.execute("SELECT * FROM panel_document_sessions WHERE phase='collecting' "
                                     "ORDER BY updated DESC LIMIT 1").fetchone()

    def _set_session(self, job_id, phase, *, deadline=None, error=None):
        self.state.db.execute("UPDATE panel_document_sessions SET phase=?,deadline=?,error=?,updated=? WHERE job_id=?",
                              (phase, deadline, error, self.clock(), job_id))
        self.state.db.commit()

    def _reconcile_saved_locked(self):
        self.state.db.execute("UPDATE panel_document_sessions SET phase='saved',deadline=NULL,error=NULL,updated=? "
                              "WHERE job_id IN (SELECT id FROM jobs WHERE status='saved') AND phase!='saved'",
                              (self.clock(),))
        self.state.db.commit()

    def release_for_ui(self, job_id):
        """Caller holds state.mutex; explicit editing takes over this draft."""
        row = self.state.db.execute("SELECT phase FROM panel_document_sessions WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            return
        if row["phase"] in ("scanning", "finalizing"):
            raise BridgeError("busy", "Dokument wird gerade verarbeitet. Bitte Abschluss abwarten.")
        if row["phase"] == "collecting":
            self._set_session(job_id, "needs_review", error=MANUAL)
            self._wake.set()

    def health(self):
        rows = self.state.db.execute("SELECT request_id,target,status,job_id,error,created "
                                     "FROM panel_events ORDER BY created DESC LIMIT 10").fetchall()
        session = self.state.db.execute("SELECT s.* FROM panel_document_sessions s JOIN jobs j ON j.id=s.job_id "
                                        "WHERE s.phase!='saved' AND j.status!='saved' "
                                        "ORDER BY s.updated DESC LIMIT 1").fetchone()
        info = None
        if session is not None:
            info = {"job_id": session["job_id"], "phase": session["phase"],
                    "deadline": session["deadline"], "error": session["error"],
                    "remaining_seconds": (max(0, session["deadline"] - self.clock())
                                          if session["phase"] == "collecting" and session["deadline"] is not None else None)}
        return {"enabled": True, "listener": self.listener.health(), "lexware": dict(self._lexware_health),
                "active": self.state.active_scan is not None, "document_idle_seconds": self.idle_seconds,
                "document_session": info,
                "recent_events": [{"request_id": row[0], "target": row[1], "status": row[2],
                                   "job_id": row[3], "error": row[4], "created": row[5]}
                                  for row in rows]}

    def _record(self, request_id, status, *, job_id=None, error=None):
        self.state.db.execute("UPDATE panel_events SET status=?,job_id=COALESCE(?,job_id),error=? "
                              "WHERE request_id=?", (status, job_id, error, request_id))
        self.state.db.commit()

    def _start_finalizer_locked(self, job_id):
        if self._stopping or job_id in self._finalizers:
            return
        self._track(self._finalize(job_id), "hp-document-save", finalizer=job_id)

    def _close_session_locked(self, row):
        """Claim publication under the same mutex used to admit another page."""
        job_id = row["job_id"]
        job = self.state.job(job_id)
        if job["status"] == "saved":
            self._set_session(job_id, "saved")
        elif (job["status"] != "ready" or not job["pages"]
              or job_id in self.state.saving or job_id in self.state.suggesting):
            self._set_session(job_id, "needs_review", error=MANUAL if job["status"] == "ready" else REVIEW)
        else:
            self._set_session(job_id, "finalizing")
            self._start_finalizer_locked(job_id)

    async def _close_due(self):
        """One clock-driven pass, also usable by deterministic synthetic tests."""
        async with self.state.mutex:
            self._reconcile_saved_locked()
            for row in self.state.db.execute("SELECT * FROM panel_document_sessions WHERE phase='collecting' "
                                             "AND deadline<=?", (self.clock(),)).fetchall():
                self._close_session_locked(row)
            # Publication is idempotent and can resume after a restart. No
            # physical scan or upload is resumed by this path.
            for row in self.state.db.execute("SELECT job_id FROM panel_document_sessions WHERE phase='finalizing'").fetchall():
                self._start_finalizer_locked(row[0])

    async def _timer(self):
        while not self._stopping:
            self._wake.clear()
            await self._close_due()
            row = self.state.db.execute("SELECT MIN(deadline) FROM panel_document_sessions WHERE phase='collecting'").fetchone()
            timeout = None if row[0] is None else max(0.01, row[0] - self.clock())
            try:
                if timeout is None:
                    await self._wake.wait()
                else:
                    await asyncio.wait_for(self._wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass

    async def _finalize(self, job_id):
        try:
            result = await self.state.finalize_panel_document(job_id)
            async with self.state.mutex:
                if result.get("status") != "saved":
                    raise RuntimeError("Document save not confirmed")
                self._set_session(job_id, "saved")
        except asyncio.CancelledError:
            # Root's publication helper drains any active PDF worker before
            # cancellation returns. Keep a durable recovery claim otherwise.
            async with self.state.mutex:
                if self.state.job(job_id).get("status") == "saved":
                    self._set_session(job_id, "saved")
            raise
        except Exception:
            async with self.state.mutex:
                if self.state.job(job_id).get("status") == "saved":
                    self._set_session(job_id, "saved")
                else:
                    self._set_session(job_id, "needs_review", error="Automatisches Speichern nicht abgeschlossen. Entwurf in Dokumente prüfen.")
        finally:
            self._wake.set()

    async def callback(self, request_id, target_key):
        """Durably admit an event, then return so newer busy events can be rejected."""
        try:
            if str(uuid.UUID(request_id)) != request_id or target_key not in DESTINATIONS:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid panel request") from None
        async with self.state.mutex:
            if self.state.db.execute("SELECT 1 FROM panel_events WHERE request_id=?", (request_id,)).fetchone():
                return
            error = None
            if self._stopping:
                error = "App wird beendet. Bitte später erneut am Drucker starten."
            elif (self.state.active_scan is not None or self.state.db.execute(
                    "SELECT 1 FROM panel_document_sessions WHERE phase='scanning' LIMIT 1").fetchone()):
                error = "Scanner ist beschäftigt. Kein weiterer Scan wurde vorgemerkt."
            elif target_key == "documents" and not self.state.settings.get("scan_enabled"):
                error = "Dokumentenscannen ist deaktiviert."
            job_id = None
            if not error:
                self._reconcile_saved_locked()
                row = self._session()
                if row is not None:
                    if target_key == "lexware" or row["deadline"] <= self.clock():
                        # Close before assigning another physical request. The
                        # save task does not hold the scanner's global busy flag.
                        self._close_session_locked(row)
                    else:
                        job = self.state.job(row["job_id"])
                        if (job["status"] != "ready" or row["job_id"] in self.state.saving
                                or row["job_id"] in self.state.suggesting):
                            self._set_session(row["job_id"], "needs_review", error=MANUAL)
                        else:
                            job_id = row["job_id"]
                            self._set_session(job_id, "scanning", deadline=row["deadline"])
            self.state.db.execute("INSERT INTO panel_events VALUES(?,?,?,?,?,?)",
                                  (request_id, target_key, "rejected" if error else "accepted",
                                   job_id, error, self.clock()))
            self.state.db.commit()
            if error:
                return
            self.state.active_scan = "panel:" + request_id
            self._track(self._run(request_id, target_key, job_id), "hp-panel-" + target_key)
            self._ensure_timer()
            self._wake.set()

    async def _preflight(self, target_key):
        if self.lexware is None:
            self._lexware_health = {"reachable": False, "ready": False, "busy": None,
                                    "error": "Lokaler Lexware-App-Zugang ist nicht eingerichtet."}
            raise BridgeError("not_configured", self._lexware_health["error"])
        try:
            status = await self.lexware.status()
        except Exception:
            self._lexware_health = {"reachable": False, "ready": False, "busy": None,
                                    "error": "Lexware-App-Status ist nicht erreichbar."}
            raise BridgeError("unavailable", "Lexware-App-Status ist nicht erreichbar; kein Scan gestartet.") from None
        if type(status.get("busy")) is not bool:
            raise BridgeError("invalid_status", "Lexware-App-Status ist ungültig; kein Scan gestartet.")
        enabled = (status.get("scan_enabled") is True and status.get("upload_enabled") is True
                   and status.get("scanner_configured", True) is True
                   and status.get("upload_configured", True) is True)
        self._lexware_health = {"reachable": True, "ready": enabled and not status["busy"],
                                "busy": status["busy"], "error": None}
        if status["busy"]:
            raise BridgeError("busy", "In der Lexware-App läuft bereits ein Auftrag. Kein Scan wurde vorgemerkt.")
        if target_key == "lexware" and not enabled:
            raise BridgeError("disabled", "Scannen und Direktupload sind in der Lexware-App nicht bereit.")

    async def check_document_ready(self):
        await self._preflight("documents")

    async def _run(self, request_id, target_key, job_id=None):
        reservation = "panel:" + request_id
        physical_started = False
        succeeded = False
        try:
            self._record(request_id, "running", job_id=job_id)
            await self._preflight(target_key)
            if target_key == "documents":
                async with self.state.mutex:
                    if self.state.active_scan != reservation:
                        raise BridgeError("busy", "Scanner ist bereits beschäftigt; kein neuer Scan gestartet.")
                    if job_id is None:
                        job_id = self.state.create_draft(str(uuid.uuid5(uuid.UUID(request_id), "documents-draft")))
                        self.state.db.execute("INSERT INTO panel_document_sessions VALUES(?,'scanning',NULL,NULL,?)",
                                              (job_id, self.clock()))
                        self.state.db.commit()
                    self._record(request_id, "running", job_id=job_id)
                    task = self.state.begin_page(job_id, str(uuid.uuid5(uuid.UUID(request_id), "documents-page")),
                                                 reservation=reservation)
                    physical_started = True
                if task is not None:
                    await task
                job = self.state.job(job_id)
                succeeded = job.get("status") == "ready" and bool(job.get("pages"))
                async with self.state.mutex:
                    if succeeded:
                        self._set_session(job_id, "collecting", deadline=self.clock() + self.idle_seconds)
                    else:
                        self._set_session(job_id, "needs_review", error=REVIEW)
                self._record(request_id, "ready" if succeeded else "error", job_id=job_id,
                             error=None if succeeded else REVIEW)
            else:
                physical_started = True
                try:
                    job = await self.lexware.launch_scan(request_id)
                    job_id = job["id"]
                    self._record(request_id, "running", job_id=job_id)
                except BridgeError as exc:
                    if not exc.outcome_unknown:
                        physical_started = False
                        raise
                    self._record(request_id, "unknown", error="Scanstart unklar. Vorhandener Lexware-Auftrag wird geprüft; keine Wiederholung.")
                job = await self.lexware.wait_job(request_id, timeout=1200)
                job_id = job.get("id", job_id)
                phase = job.get("status")
                if phase in ("uploaded", "duplicate"):
                    self._record(request_id, phase, job_id=job_id)
                else:
                    self._record(request_id, "needs_review", job_id=job_id,
                                 error="Lexware-Upload nicht eindeutig bestätigt. Auftrag in Lexware Upload prüfen; keine Wiederholung.")
        except asyncio.CancelledError:
            self._record(request_id, "interrupted", job_id=job_id, error=INTERRUPTED)
            raise
        except BridgeError as exc:
            self._record(request_id, "unknown" if physical_started or exc.outcome_unknown else "rejected",
                         job_id=job_id, error=exc.public_message)
        except Exception:
            self._record(request_id, "unknown" if physical_started else "error", job_id=job_id,
                         error="Vorgang nicht bestätigt. Status in der zuständigen App prüfen; keine automatische Wiederholung.")
        finally:
            async with self.state.mutex:
                if target_key == "documents" and job_id is not None and not succeeded:
                    row = self.state.db.execute("SELECT * FROM panel_document_sessions WHERE job_id=?", (job_id,)).fetchone()
                    if row is not None and row["phase"] == "scanning":
                        if not physical_started and row["deadline"] is not None:
                            self._set_session(job_id, "collecting", deadline=row["deadline"])
                        else:
                            self._set_session(job_id, "needs_review", error=REVIEW)
                if self.state.active_scan in (reservation, job_id):
                    self.state.active_scan = None
                self._wake.set()
