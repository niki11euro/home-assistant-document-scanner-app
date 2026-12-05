"""Route fresh HP panel events to existing, one-shot scan workflows.

The listener only reports button events. This coordinator journals acceptance
before starting work and never retries a scan or an upload automatically.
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


class HPPanel:
    def __init__(self, state, printer_url, lexware_client, *, listener_factory=WalkupListener):
        self.state = state
        self.lexware = lexware_client
        self._tasks = set()
        self._stopping = False
        self._lexware_health = {"reachable": False, "ready": False, "busy": None, "error": None}
        state.db.execute("""CREATE TABLE IF NOT EXISTS panel_events(
            request_id TEXT PRIMARY KEY, target TEXT NOT NULL, status TEXT NOT NULL,
            job_id TEXT, error TEXT, created REAL NOT NULL)""")
        state.db.execute("UPDATE panel_events SET status='interrupted',error=? "
                         "WHERE status IN ('accepted','running')", (INTERRUPTED,))
        state.db.commit()
        self.listener = listener_factory(printer_url, DESTINATIONS, self.callback,
                                        state_path=Path(state.data) / "hp_walkup.json")

    async def start(self):
        self._stopping = False
        try:
            await self._preflight("documents")
        except BridgeError:
            pass  # Readiness is visible; connecting never starts a scan.
        await self.listener.start()

    async def stop(self):
        self._stopping = True
        # Stop admitting printer events before cancelling any active workflow.
        await self.listener.stop()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def health(self):
        rows = self.state.db.execute("SELECT request_id,target,status,job_id,error,created "
                                     "FROM panel_events ORDER BY created DESC LIMIT 10").fetchall()
        return {"enabled": True, "listener": self.listener.health(), "lexware": dict(self._lexware_health),
                "active": self.state.active_scan is not None,
                "recent_events": [{"request_id": row[0], "target": row[1], "status": row[2],
                                   "job_id": row[3], "error": row[4], "created": row[5]}
                                  for row in rows]}

    def _record(self, request_id, status, *, job_id=None, error=None):
        self.state.db.execute("UPDATE panel_events SET status=?,job_id=COALESCE(?,job_id),error=? "
                              "WHERE request_id=?", (status, job_id, error, request_id))
        self.state.db.commit()

    async def callback(self, request_id, target_key):
        """Durably admit an event, then return so newer busy events can be rejected."""
        try:
            if str(uuid.UUID(request_id)) != request_id or target_key not in DESTINATIONS:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError("Invalid panel request") from None
        async with self.state.mutex:
            if self.state.db.execute("SELECT 1 FROM panel_events WHERE request_id=?",
                                     (request_id,)).fetchone():
                return
            error = None
            if self._stopping:
                error = "App wird beendet. Bitte später erneut am Drucker starten."
            elif self.state.active_scan is not None:
                error = "Scanner ist beschäftigt. Kein weiterer Scan wurde vorgemerkt."
            elif target_key == "documents" and not self.state.settings.get("scan_enabled"):
                error = "Dokumentenscannen ist deaktiviert."
            self.state.db.execute("INSERT INTO panel_events VALUES(?,?,?,?,?,?)",
                                  (request_id, target_key, "rejected" if error else "accepted",
                                   None, error, time.time()))
            self.state.db.commit()
            if error:
                return
            self.state.active_scan = "panel:" + request_id
            task = asyncio.create_task(self._run(request_id, target_key), name="hp-panel-" + target_key)
            self._tasks.add(task)
            self.state.tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(self.state.tasks.discard)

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
        # A previous ambiguous Lexware response must not allow a UI rescan
        # while that separate application is still scanning or unreachable.
        await self._preflight("documents")

    async def _run(self, request_id, target_key):
        reservation = "panel:" + request_id
        job_id = None
        physical_started = False
        try:
            self._record(request_id, "running")
            await self._preflight(target_key)
            if target_key == "documents":
                async with self.state.mutex:
                    if self.state.active_scan != reservation:
                        raise BridgeError("busy", "Scanner ist bereits beschäftigt; kein neuer Scan gestartet.")
                    job_id = self.state.create_draft(str(uuid.uuid5(uuid.UUID(request_id), "documents-draft")))
                    self._record(request_id, "running", job_id=job_id)
                    task = self.state.begin_page(job_id, str(uuid.uuid5(uuid.UUID(request_id), "documents-page")),
                                                 reservation=reservation)
                    physical_started = True
                if task is not None:
                    await task
                job = self.state.job(job_id)
                success = job.get("status") == "ready" and bool(job.get("pages"))
                self._record(request_id, "ready" if success else "error", job_id=job_id,
                             error=None if success else "Dokumentenscan nicht abgeschlossen. Entwurf in Dokumente prüfen; kein Rescan.")
            else:
                # The request ID was committed before this only physical POST.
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
                # GET-only reconciliation also handles an ambiguous POST result.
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
                if self.state.active_scan in (reservation, job_id):
                    self.state.active_scan = None
