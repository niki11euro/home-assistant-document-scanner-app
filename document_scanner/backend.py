"""Private scanner: explicit scans; panel batches finish with authorized AI naming."""
from __future__ import annotations

import asyncio
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import time
import unicodedata
import uuid
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import aiohttp
from aiohttp import web
from PIL import Image, UnidentifiedImageError
from pypdf import PdfReader, PdfWriter

from hp_panel import HPPanel
from lexware_bridge_client import BridgeError, LexwareBridgeClient
from migration import MigrationError, export_state, import_state
from naming import AI_NAMING_INSTRUCTIONS, metadata_filename

MAX_PAGE_BYTES = 25 * 1024 * 1024
MAX_JOB_BYTES = 250 * 1024 * 1024
MAX_PAGES = 30
MAX_PIXELS = 50_000_000
JPG_PIPELINE = "JPG | @:pipeline.high-quality"
Image.MAX_IMAGE_PIXELS = MAX_PIXELS


class Problem(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message, self.status = message, status


def identifier(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise Problem("Ungültige Kennung.") from None


def normalize_filename(value):
    if not isinstance(value, str):
        raise Problem("Bitte einen Dateinamen eingeben.")
    name = unicodedata.normalize("NFC", value).strip()
    if not name or len(name.encode("utf-8")) > 180:
        raise Problem("Dateiname fehlt oder ist zu lang (maximal 180 UTF-8-Bytes).")
    if any(ord(c) < 32 or ord(c) == 127 for c in name) or re.search(r'[<>:"/\\|?*]', name):
        raise Problem("Der Dateiname enthält unzulässige Zeichen.")
    if name.startswith(".") or name.endswith((".", " ")):
        raise Problem("Ungültiger Dateiname.")
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    name = re.sub(r"\s+", "_", name)
    stem = name.split(".", 1)[0].upper()
    if not name or stem in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in "0123456789¹²³"), *(f"LPT{i}" for i in "0123456789¹²³")}:
        raise Problem("Reservierter Dateiname.")
    result = name + ".pdf"
    if len(result.encode("utf-8")) > 180:
        raise Problem("Dateiname ist zu lang.")
    return result


def checked(path: Path, root: Path):
    """Only internally generated paths, with no symlink component."""
    path = Path(path)
    try:
        path.relative_to(root)
    except ValueError:
        raise Problem("Unzulässiger Dateipfad.") from None
    for candidate in (root, *reversed(path.relative_to(root).parents), path):
        p = candidate if candidate.is_absolute() else root / candidate
        if p.is_symlink():
            raise Problem("Symbolische Verknüpfungen sind nicht erlaubt.")
    if path.resolve(strict=False).is_relative_to(root.resolve()) is False:
        raise Problem("Unzulässiger Dateipfad.")
    return path


def make_root(value):
    p = Path(value).absolute()
    for ancestor in (p, *p.parents):
        try:
            if stat.S_ISLNK(ancestor.lstat().st_mode):
                raise Problem("Speicherpfad darf keine Verknüpfung enthalten.", 503)
        except FileNotFoundError:
            pass
    p.mkdir(parents=True, exist_ok=True, mode=0o700)
    return p.resolve()


def free_space(root, minimum, extra=0):
    if shutil.disk_usage(root).free < minimum + extra:
        raise Problem("Nicht genügend freier Speicherplatz.", 507)


async def read_limited(response, maximum):
    data = bytearray()
    async for part in response.content.iter_chunked(65536):
        data.extend(part)
        if len(data) > maximum:
            raise Problem("Antwort überschreitet das Größenlimit.", 413)
    return bytes(data)


class Scanner:
    def __init__(self, settings):
        self.settings = settings

    async def scan_page(self):
        base = self.settings["scanner_url"].rstrip("/")
        timeout = aiohttp.ClientTimeout(total=90, connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(base + "/api/v1/context", allow_redirects=False) as response:
                if response.status != 200:
                    raise Problem("Scanner-Kontext konnte nicht gelesen werden.", 502)
                raw = await read_limited(response, 2 * 1024 * 1024)
                context = json.loads(raw)
            devices = context.get("devices", [])
            wanted = self.settings.get("scanner_device_id")
            matches = [d for d in devices if not wanted or d.get("id") == wanted]
            if len(matches) != 1:
                raise Problem("Scanner nicht eindeutig gefunden; Gerätekennung prüfen.", 502)
            device = matches[0]
            features = device.get("features", {})
            params = {"deviceId": device["id"], "mode": self.settings["scan_mode"],
                      "source": self.settings["scan_source"], "resolution": self.settings["scan_resolution"],
                      "top": 0, "left": 0, "width": 210, "height": 297,
                      "brightness": 1000, "contrast": 1000}
            for key in ("mode", "source", "resolution"):
                feature = features.get("--" + key, {})
                allowed = feature.get("options", [])
                value = params[key]
                limits = feature.get("limits", [])
                if isinstance(limits, dict):
                    limits = [limits.get("min", limits.get("minimum")), limits.get("max", limits.get("maximum"))]
                supported = any(str(x) == str(value) for x in allowed)
                if key == "resolution" and isinstance(limits, list) and len(limits) == 2 and all(isinstance(n, (int, float)) for n in limits):
                    supported = supported or limits[0] <= value <= limits[1]
                if not supported:
                    raise Problem("Scanner unterstützt die gewählte Scan-Einstellung nicht.", 502)
            options = device.get("settings", {}).get("pipeline", {}).get("options", [])
            if JPG_PIPELINE not in options:
                raise Problem("Die bestätigte JPEG-Pipeline fehlt im Scanner-Kontext.", 502)
            # Exactly one physical request: no retries, including network failures.
            payload = {"params": params, "pipeline": JPG_PIPELINE,
                       "filters": [], "batch": "none", "index": 1}
            async with session.post(base + "/api/v1/scan", json=payload, allow_redirects=False,
                                    timeout=aiohttp.ClientTimeout(total=900, connect=10)) as response:
                if response.status != 200:
                    raise Problem("Scan fehlgeschlagen; nicht automatisch wiederholt.", 502)
                raw = await read_limited(response, 1024 * 1024)
                result = json.loads(raw)
            name = result.get("file", {}).get("name")
            if not isinstance(name, str) or not name or len(name) > 500 or "/" in name or "\\" in name or name in (".", ".."):
                raise Problem("Scanner lieferte keinen gültigen Dateiverweis.", 502)
            async with session.get(base + "/api/v1/files/" + quote(name, safe=""), allow_redirects=False) as response:
                if response.status != 200:
                    raise Problem("Scan wurde erstellt, konnte aber nicht abgeholt werden; kein Rescan.", 502)
                return await read_limited(response, MAX_PAGE_BYTES)


async def ai_suggest(text, settings):
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise Problem("Home-Assistant-Zugang der App fehlt.", 503)
    payload = {
        "entity_id": settings["ai_entity_id"], "task_name": "Privater Dokumentenname",
        "instructions": AI_NAMING_INSTRUCTIONS + "\n\nOCR-Dokumentdaten:\n" + text[:32000],
        "structure": {k: {"description": label, "required": True, "selector": {"text": {}}}
                      for k, label in (("date", "Belegtes Dokumentdatum YYYY-MM-DD oder leer"),
                                       ("sender", "Kurzer Absender ohne Rechtsform/Abteilung oder leer"),
                                       ("type", "Präziser Dokumenttyp, z. B. Gewerbeummeldung, oder leer"),
                                       ("subject", "Optionaler konkreter Anlass ohne Wiederholungen oder leer"))}}
    timeout = aiohttp.ClientTimeout(total=50, connect=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post("http://supervisor/core/api/services/ai_task/generate_data?return_response",
                                json=payload, headers={"Authorization": "Bearer " + token},
                                allow_redirects=False) as response:
            if response.status != 200:
                raise Problem("KI-Vorschlag nicht verfügbar. Manueller Name ist weiterhin möglich.", 502)
            raw = await read_limited(response, 1024 * 1024)
            return json.loads(raw).get("service_response", {}).get("data", {})


def filename_from_metadata(data):
    try:
        return normalize_filename(metadata_filename(data))
    except ValueError:
        raise Problem("KI lieferte keinen verwendbaren Vorschlag.", 502)


class State:
    def __init__(self, settings, scanner_factory, ai):
        self.settings = settings
        self.data = make_root(settings["data_dir"])
        self.archive = make_root(settings["archive_dir"])
        self.pages_root = checked(self.data / "jobs", self.data)
        self.pages_root.mkdir(exist_ok=True, mode=0o700)
        db_path = checked(self.data / "jobs.sqlite3", self.data)
        if db_path.exists() and not stat.S_ISREG(db_path.stat().st_mode):
            raise Problem("Ungültiger Job-Speicher.", 503)
        self.db = sqlite3.connect(db_path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, request_id TEXT UNIQUE,
            status TEXT, filename TEXT, error TEXT, pending_request_id TEXT, created REAL);
          CREATE TABLE IF NOT EXISTS pages(id TEXT PRIMARY KEY, job_id TEXT, request_id TEXT UNIQUE);
          CREATE TABLE IF NOT EXISTS page_settings(page_id TEXT PRIMARY KEY,
            dpi INTEGER NOT NULL CHECK(dpi IN (200, 300)));
          CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, kind TEXT, job_id TEXT);
        """)
        self.db.execute("UPDATE jobs SET status='error', error=? WHERE status='scanning'",
                        ("App wurde während des Scans beendet. Ergebnis unklar; kein automatischer Rescan.",))
        # A crash after atomic publication must not require overwriting/re-saving.
        for row in self.db.execute("SELECT id,filename FROM jobs WHERE filename IS NOT NULL AND status!='saved'").fetchall():
            try:
                path = checked(self.archive / normalize_filename(row["filename"]), self.archive)
                if path.is_file() and PdfReader(path).metadata.get("/DocScanJobID") == row["id"]:
                    self.db.execute("UPDATE jobs SET status='saved',error=NULL WHERE id=?", (row["id"],))
            except Exception:
                pass  # Never infer ownership from filename alone.
        self.db.commit()
        self.csrf = secrets.token_urlsafe(32)
        self.tasks = set()
        self.mutex = asyncio.Lock()
        self.active_scan = None
        self.suggesting = set()
        self.saving = set()
        self.scanner_factory = scanner_factory or Scanner
        self.ai = ai or ai_suggest

    @property
    def minimum(self):
        return int(self.settings["min_free_mb"]) * 1024 * 1024

    def row(self, job_id):
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (identifier(job_id),)).fetchone()
        if row is None:
            raise Problem("Dokument nicht gefunden.", 404)
        return row

    def job_dir(self, job_id):
        return checked(self.pages_root / identifier(job_id), self.data)

    def page_path(self, job_id, page_id, suffix=".jpg"):
        return checked(self.job_dir(job_id) / (identifier(page_id) + suffix), self.data)

    def pages(self, job_id):
        # Pages from earlier app versions have no settings row and were scanned at 300 dpi.
        return self.db.execute("""SELECT p.*, COALESCE(s.dpi, 300) AS dpi FROM pages p
            LEFT JOIN page_settings s ON s.page_id=p.id WHERE p.job_id=? ORDER BY p.rowid""",
            (identifier(job_id),)).fetchall()

    def job(self, job_id):
        row = self.row(job_id)
        result = {k: row[k] for k in ("id", "status", "filename", "error", "pending_request_id")}
        result["created_at"] = datetime.fromtimestamp(row["created"], timezone.utc).isoformat().replace("+00:00", "Z")
        result["request_id"] = result["create_request_id"] = row["request_id"]
        result["processing"] = (job_id in self.saving or job_id in self.suggesting
                                or self.panel_finalizing(job_id))
        result["pages"] = [{"id": p["id"], "request_id": p["request_id"], "dpi": p["dpi"],
                            "preview_url": f"api/jobs/{row['id']}/pages/{p['id']}"} for p in self.pages(row["id"])]
        return result

    def panel_finalizing(self, job_id):
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='panel_document_sessions'").fetchone():
            return False
        row = self.db.execute("SELECT phase FROM panel_document_sessions WHERE job_id=?", (job_id,)).fetchone()
        return bool(row and row[0] == "finalizing")

    def replay(self, rid, kind, job_id=None):
        row = self.db.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
        if row and (row["kind"] != kind or (job_id and row["job_id"] != job_id)):
            raise Problem("Anfragekennung wurde bereits anders verwendet.", 409)
        return row

    def create_draft(self, rid):
        """Caller holds mutex; the UI and printer panel share the same journal."""
        rid = identifier(rid)
        if old := self.replay(rid, "create"):
            return old["job_id"]
        if self.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] >= 2000:
            raise Problem("Job-Limit erreicht.", 409)
        free_space(self.data, self.minimum)
        jid = str(uuid.uuid4())
        self.job_dir(jid).mkdir(mode=0o700)
        with self.db:
            self.db.execute("INSERT INTO jobs VALUES(?,?,'ready',NULL,NULL,NULL,?)", (jid, rid, time.time()))
            self.db.execute("INSERT INTO requests VALUES(?,'create',?)", (rid, jid))
        return jid

    def begin_page(self, jid, rid, reservation=None):
        """Durably accept one page before scheduling its only physical request."""
        jid, rid = identifier(jid), identifier(rid)
        self.row(jid)
        if self.replay(rid, "page", jid):
            return None
        if not self.settings["scan_enabled"]:
            raise Problem("Scannen ist deaktiviert.", 409)
        if ((self.active_scan is not None and self.active_scan != reservation)
                or jid in self.saving or jid in self.suggesting or self.panel_finalizing(jid)):
            raise Problem("Ein Vorgang läuft bereits. Status prüfen.", 409)
        if self.row(jid)["status"] == "saved":
            raise Problem("Gespeichertes Dokument kann nicht erweitert werden.", 409)
        if len(self.pages(jid)) >= MAX_PAGES:
            raise Problem("Maximal 30 Seiten pro Dokument.", 413)
        free_space(self.data, self.minimum, MAX_PAGE_BYTES)
        with self.db:
            self.db.execute("INSERT INTO requests VALUES(?,'page',?)", (rid, jid))
            self.db.execute("UPDATE jobs SET status='scanning',error=NULL,pending_request_id=? WHERE id=?", (rid, jid))
        self.active_scan = jid
        task = asyncio.create_task(self.scan(jid, rid))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def scan(self, job_id, request_id):
        try:
            scan_settings = dict(self.settings)
            scanner = self.scanner_factory(scan_settings)
            data = await asyncio.wait_for(scanner.scan_page(), timeout=910)
            if not isinstance(data, bytes) or len(data) > MAX_PAGE_BYTES:
                raise Problem("Ungültige oder zu große Scandatei.")
            def validate():
                with Image.open(io.BytesIO(data)) as image:
                    if image.format != "JPEG" or image.width * image.height > MAX_PIXELS:
                        raise Problem("Scanner lieferte kein zulässiges JPEG.")
                    image.verify()
            await asyncio.to_thread(validate)
            free_space(self.data, self.minimum, len(data))
            total = sum(self.page_path(job_id, p["id"]).stat().st_size for p in self.pages(job_id))
            if total + len(data) > MAX_JOB_BYTES:
                raise Problem("Dokument überschreitet das Größenlimit.")
            page_id = str(uuid.uuid4())
            path = self.page_path(job_id, page_id)
            # The directory and filename are generated by us, never by scanservjs.
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            with self.db:
                self.db.execute("INSERT INTO pages VALUES(?,?,?)", (page_id, job_id, request_id))
                self.db.execute("INSERT INTO page_settings VALUES(?,?)", (page_id, scan_settings["scan_resolution"]))
                self.db.execute("UPDATE jobs SET status='ready',error=NULL,pending_request_id=NULL WHERE id=?", (job_id,))
        except asyncio.CancelledError:
            self.db.execute("UPDATE jobs SET status='error',error=? WHERE id=?",
                            ("Scan unterbrochen; Ergebnis unklar. Kein automatischer Rescan.", job_id))
            self.db.commit()
            raise
        except Exception as exc:
            message = exc.message if isinstance(exc, Problem) else "Scan nicht abgeschlossen; Ergebnis unklar. Kein automatischer Rescan."
            self.db.execute("UPDATE jobs SET status='error',error=? WHERE id=?", (message, job_id))
            self.db.commit()
        finally:
            self.active_scan = None

    async def ocr(self, job_id):
        texts = []
        source_pages = self.pages(job_id)
        # Include every page, even for long first pages. Keep the bounded AI input
        # distributed across the document instead of silently omitting later pages.
        per_page = max(512, 31000 // max(1, len(source_pages)))
        for index, page in enumerate(source_pages, 1):
            path = self.page_path(job_id, page["id"])
            text_path = self.page_path(job_id, page["id"], ".txt")
            pdf_path = self.page_path(job_id, page["id"], ".pdf")
            if not text_path.exists() or not pdf_path.exists():
                free_space(self.data, self.minimum, path.stat().st_size * 3)
                process = await asyncio.create_subprocess_exec(
                    "tesseract", str(path), str(path.with_suffix("")), "--dpi", str(page["dpi"]), "-l", "deu+eng", "txt", "pdf",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                try:
                    code = await process.wait()
                except asyncio.CancelledError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
                    for p in (text_path, pdf_path):
                        p.unlink(missing_ok=True)
                    raise
                if code != 0:
                    for p in (text_path, pdf_path):
                        p.unlink(missing_ok=True)
                    raise Problem("Texterkennung nicht verfügbar. Manueller Name ist weiterhin möglich.", 502)
            if text_path.stat().st_size > 2 * 1024 * 1024:
                raise Problem("Erkannter Text ist zu groß.", 413)
            content = text_path.read_text(encoding="utf-8", errors="replace")
            texts.append(f"[Seite {index}]\n" + content[:per_page])
        return "\n\n".join(texts)[:32000]

    def _owned_archive(self, job_id, filename):
        if not filename:
            return False
        try:
            path = checked(self.archive / normalize_filename(filename), self.archive)
            return path.is_file() and PdfReader(path).metadata.get("/DocScanJobID") == job_id
        except Exception:
            return False

    def _automatic_name(self, job_id, proposed):
        from naming import filename_with_suffix
        used = {p.name.casefold() for p in self.archive.iterdir()}
        used.update(row[0].casefold() for row in self.db.execute(
            "SELECT filename FROM jobs WHERE filename IS NOT NULL AND id!=?", (job_id,)))
        for number in range(1, 10001):
            candidate = normalize_filename(filename_with_suffix(proposed, number))
            if candidate.casefold() not in used:
                return candidate
        raise Problem("Kein freier kurzer Dateiname gefunden. Entwurf bleibt erhalten.", 409)

    async def _publish_reserved(self, job_id, name, pages_snapshot, warning=None):
        # Publication never holds the global scanner mutex. A cancelled task must
        # wait for its filesystem worker before SQLite can be closed at shutdown.
        worker = asyncio.create_task(asyncio.to_thread(self.build_pdf, job_id, name, pages_snapshot))
        cancelled = False
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled = True
            await worker
        async with self.mutex:
            self.db.execute("UPDATE jobs SET status='saved',error=?,pending_request_id=NULL WHERE id=?",
                            (warning, job_id))
            self.db.commit()
        if cancelled:
            raise asyncio.CancelledError
        return self.job(job_id)

    async def save_document(self, job_id, name):
        """Explicit UI save; reserve under mutex, build outside the scanner lock."""
        async with self.mutex:
            row = self.row(job_id)
            if row["status"] == "saved":
                return self.job(job_id)
            if row["status"] == "scanning" or job_id in self.suggesting or job_id in self.saving or self.panel_finalizing(job_id):
                raise Problem("Dokument wird noch verarbeitet.", 409)
            if not self.pages(job_id):
                raise Problem("Dokument hat noch keine Seiten.", 409)
            if self._owned_archive(job_id, row["filename"]):
                self.db.execute("UPDATE jobs SET status='saved',error=NULL WHERE id=?", (job_id,))
                self.db.commit()
                return self.job(job_id)
            if any(r[0].casefold() == name.casefold() for r in self.db.execute(
                    "SELECT filename FROM jobs WHERE filename IS NOT NULL AND id!=?", (job_id,))):
                raise Problem("Dateiname wird bereits von einem anderen Dokument verwendet.", 409)
            self.saving.add(job_id)
            self.db.execute("UPDATE jobs SET filename=? WHERE id=?", (name, job_id))
            self.db.commit()
            pages_snapshot = [dict(p) for p in self.pages(job_id)]
        try:
            return await self._publish_reserved(job_id, name, pages_snapshot)
        finally:
            self.saving.discard(job_id)

    async def finalize_panel_document(self, job_id):
        """Automatically finish one closed printer batch; never invoke a scanner."""
        async with self.mutex:
            row = self.row(job_id)
            if row["status"] == "saved":
                return self.job(job_id)
            if row["status"] != "ready" or not self.pages(job_id) or job_id in self.saving or job_id in self.suggesting:
                raise Problem("Dokument ist noch nicht sicher abgeschlossen. Entwurf bitte prüfen.", 409)
            if self._owned_archive(job_id, row["filename"]):
                self.db.execute("UPDATE jobs SET status='saved',error=NULL WHERE id=?", (job_id,))
                self.db.commit()
                return self.job(job_id)
            self.saving.add(job_id)
        warning = None
        try:
            async def name_work():
                text = await self.ocr(job_id)
                if not text.strip() or not re.sub(r"\[Seite \d+\]", "", text).strip():
                    raise Problem("Kein lesbarer Text erkannt.", 422)
                return filename_from_metadata(await self.ai(text, self.settings))
            if self.settings.get("ai_enabled"):
                try:
                    name = await asyncio.wait_for(name_work(), timeout=90)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    name = None
                    warning = "Automatisch gespeichert; KI-Name nicht verfügbar. Kurzen Scannamen bei Bedarf anpassen."
            else:
                name = None
                warning = "Automatisch gespeichert; KI-Benennung ist deaktiviert."
            if name is None:
                name = "Scan_" + datetime.now().astimezone().strftime("%Y-%m-%d_%H%M%S") + ".pdf"
            async with self.mutex:
                # The per-job save reservation has prevented any page mutation
                # throughout OCR and AI. Lexware may scan independently meanwhile.
                name = self._automatic_name(job_id, name)
                self.db.execute("UPDATE jobs SET filename=? WHERE id=?", (name, job_id))
                self.db.commit()
                pages_snapshot = [dict(p) for p in self.pages(job_id)]
            return await self._publish_reserved(job_id, name, pages_snapshot, warning)
        finally:
            self.saving.discard(job_id)

    def build_pdf(self, job_id, filename=None, source_pages=None):
        """Publish a complete PDF once, using a no-overwrite hard link on the same filesystem."""
        filename = filename or self.row(job_id)["filename"]
        source_pages = source_pages if source_pages is not None else self.pages(job_id)
        if not source_pages:
            raise Problem("Dokument hat noch keine Seiten.", 409)
        free_space(self.archive, self.minimum, sum(self.page_path(job_id, p["id"]).stat().st_size for p in source_pages) * 3)
        target = checked(self.archive / filename, self.archive)
        for existing in self.archive.iterdir():
            if existing.name.casefold() == target.name.casefold():
                raise Problem("Dieser Dateiname ist bereits vorhanden. Bitte anderen Namen wählen.", 409)
        writer = PdfWriter()
        writer.add_metadata({"/DocScanJobID": job_id})
        streams = []
        temp_path = None
        try:
            for p in source_pages:
                ocr_pdf = self.page_path(job_id, p["id"], ".pdf")
                if ocr_pdf.exists():
                    stream = io.BytesIO(ocr_pdf.read_bytes())
                else:
                    stream = io.BytesIO()
                    with Image.open(self.page_path(job_id, p["id"])) as image:
                        rgb = image.convert("RGB")
                        rgb.save(stream, format="PDF", resolution=p["dpi"])
                        rgb.close()
                    stream.seek(0)
                streams.append(stream)
                reader = PdfReader(stream)
                for page in reader.pages:
                    writer.add_page(page)
            fd, temp = tempfile.mkstemp(prefix=".docscan-", suffix=".tmp", dir=self.archive)
            temp_path = checked(Path(temp), self.archive)
            with os.fdopen(fd, "wb") as handle:
                writer.write(handle)
                handle.flush()
                os.fsync(handle.fileno())
            if temp_path.stat().st_size > MAX_JOB_BYTES:
                raise Problem("PDF überschreitet das Größenlimit.", 413)
            # Crash recovery: the durable target name was reserved before publication.
            os.link(temp_path, target, follow_symlinks=False)
            directory = os.open(self.archive, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except FileExistsError:
            raise Problem("Dieser Dateiname ist bereits vorhanden.", 409) from None
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            writer.close()
            for stream in streams:
                stream.close()


def create_app(settings=None, scanner_factory=None, ai=None, *, allow_test_loopback=False):
    defaults = {"scanner_url": "http://172.30.32.1:8080", "scanner_device_id": "", "scan_enabled": False,
                "ai_enabled": True, "ai_entity_id": "ai_task.openai_ai_task_general_api", "min_free_mb": 512,
                "scan_resolution": 300, "scan_mode": "Color", "scan_source": "Flatbed",
                "hp_panel_enabled": False, "hp_printer_url": "",
                "lexware_bridge_url": "http://103bca87-lexware-upload-bridge:8099",
                "lexware_bridge_token": "", "migration_import_file": "", "migration_import_sha256": ""}
    options_path = Path(os.environ.get("DATA_DIR", "/data")) / "options.json"
    if settings is None and options_path.is_file() and not options_path.is_symlink():
        with options_path.open() as handle:
            loaded = json.load(handle)
        defaults.update({k: v for k, v in loaded.items() if k in defaults})
    if settings:
        defaults.update(settings)
    defaults["data_dir"] = os.environ.get("DATA_DIR", str(defaults.get("data_dir", "/data")))
    defaults["archive_dir"] = os.environ.get("ARCHIVE_DIR", str(defaults.get("archive_dir", "/share/Privat/Dokumente")))
    url = urlsplit(defaults["scanner_url"])
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise Problem("Ungültige Scanner-Adresse.", 503)
    if not isinstance(defaults["min_free_mb"], int) or not 0 <= defaults["min_free_mb"] <= 100000:
        raise Problem("Ungültige Speicherreserve.", 503)
    if type(defaults["scan_resolution"]) is not int or defaults["scan_resolution"] not in (200, 300):
        raise Problem("Scan-Auflösung muss 200 oder 300 dpi sein.", 503)
    if defaults["migration_import_file"]:
        if not re.fullmatch(r"[0-9a-f]{64}", defaults["migration_import_sha256"]):
            raise Problem("Für die Datenübernahme fehlt die bestätigte SHA-256-Prüfsumme.", 503)
        try:
            import_state(defaults["data_dir"], Path(defaults["archive_dir"]).parent,
                         defaults["migration_import_file"], expected_sha256=defaults["migration_import_sha256"])
        except MigrationError as exc:
            raise Problem(exc.message, 503) from None
    state = State(defaults, scanner_factory, ai)
    migration_status = {"locked": False, "export": None, "error": None}
    panel = None
    if defaults["hp_panel_enabled"]:
        panel = HPPanel(state, defaults["hp_printer_url"],
                        LexwareBridgeClient(defaults["lexware_bridge_url"], defaults["lexware_bridge_token"]))

    @web.middleware
    async def boundary(request, handler):
        try:
            peer = request.remote or ""
            # Transport peer, never a spoofable Forwarded-For header. No option/env bypass.
            if peer != "172.30.32.2" and not (allow_test_loopback and peer in ("127.0.0.1", "::1")):
                raise Problem("Zugriff nur über Home Assistant Ingress erlaubt.", 403)
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                if not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), state.csrf):
                    raise Problem("Sicherheitskennung fehlt oder ist abgelaufen. Seite neu laden.", 403)
                origin = request.headers.get("Origin")
                if origin:
                    parsed = urlsplit(origin)
                    hosts = {request.host.casefold()}
                    if peer == "172.30.32.2" and request.headers.get("X-Forwarded-Host"):
                        hosts.add(request.headers["X-Forwarded-Host"].casefold())
                    if parsed.scheme not in ("http", "https") or parsed.netloc.casefold() not in hosts or parsed.path not in ("", "/"):
                        raise Problem("Anfrage-Ursprung ist nicht erlaubt.", 403)
                if migration_status["locked"] and request.path != "/api/migration/export":
                    raise Problem("Datenübernahme vorbereitet. Vor weiteren Scans diese App neu starten.", 409)
            response = await handler(request)
        except Problem as exc:
            response = web.json_response({"error": exc.message}, status=exc.status)
        except web.HTTPException as exc:
            response = web.json_response({"error": "Anfrage nicht zulässig."}, status=exc.status)
        except Exception:
            response = web.json_response({"error": "Vorgang fehlgeschlagen. Dokument bleibt erhalten; bitte Status prüfen."}, status=500)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    app = web.Application(middlewares=[boundary], client_max_size=16 * 1024)
    app["state"] = state

    async def body(request):
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError
            return data
        except (ValueError, UnicodeError):
            raise Problem("Ungültige Anfrage.") from None

    async def status(request):
        rows = state.db.execute("SELECT id FROM jobs ORDER BY created DESC LIMIT 200").fetchall()
        return web.json_response({"csrf": state.csrf, "scan_enabled": bool(defaults["scan_enabled"]),
                                  "ai_enabled": bool(defaults["ai_enabled"]), "scan_resolution": defaults["scan_resolution"],
                                  "busy": state.active_scan is not None,
                                  "migration": dict(migration_status),
                                  "hp_panel": panel.health() if panel else {"enabled": False},
                                  "jobs": [state.job(r["id"]) for r in rows]})

    async def create_job(request):
        data = await body(request)
        rid = identifier(data.get("request_id"))
        async with state.mutex:
            if old := state.replay(rid, "create"):
                return web.json_response({"job": state.job(old["job_id"])})
            jid = state.create_draft(rid)
            return web.json_response({"job": state.job(jid)}, status=201)

    async def add_page(request):
        jid = identifier(request.match_info["job_id"])
        rid = identifier((await body(request)).get("request_id"))
        async with state.mutex:
            state.row(jid)
            if state.replay(rid, "page", jid):
                return web.json_response({"job": state.job(jid)}, status=202)
            if panel:
                try:
                    await panel.check_document_ready()
                    panel.release_for_ui(jid)
                except BridgeError as exc:
                    raise Problem(exc.public_message, 409) from None
            state.begin_page(jid, rid)
            return web.json_response({"job": state.job(jid)}, status=202)

    async def suggest(request):
        jid = identifier(request.match_info["job_id"])
        await body(request)
        async with state.mutex:
            row = state.row(jid)
            if not defaults["ai_enabled"]:
                raise Problem("KI-Vorschläge sind deaktiviert.", 409)
            if row["status"] in ("scanning", "saved") or jid in state.suggesting or jid in state.saving:
                raise Problem("Dokument wird bereits verarbeitet oder ist gespeichert.", 409)
            if not state.pages(jid):
                raise Problem("Dokument hat noch keine Seiten.", 409)
            if panel:
                try:
                    panel.release_for_ui(jid)
                except BridgeError as exc:
                    raise Problem(exc.public_message, 409) from None
            state.suggesting.add(jid)
        async def work():
            text = await state.ocr(jid)
            if not re.sub(r"\[Seite \d+\]", "", text).strip():
                raise Problem("Kein lesbarer Text erkannt. Bitte Namen manuell eingeben.", 422)
            return filename_from_metadata(await state.ai(text, defaults))
        try:
            name = await asyncio.wait_for(work(), timeout=60)
            return web.json_response({"filename": name})
        except (Problem, asyncio.CancelledError):
            raise
        except Exception:
            raise Problem("KI-Vorschlag nicht verfügbar. Manueller Name ist weiterhin möglich.", 502) from None
        finally:
            state.suggesting.discard(jid)

    async def save(request):
        jid = identifier(request.match_info["job_id"])
        name = normalize_filename((await body(request)).get("filename"))
        async with state.mutex:
            if panel:
                try:
                    panel.release_for_ui(jid)
                except BridgeError as exc:
                    raise Problem(exc.public_message, 409) from None
        return web.json_response({"job": await state.save_document(jid, name)})

    async def preview(request):
        jid, pid = identifier(request.match_info["job_id"]), identifier(request.match_info["page_id"])
        state.row(jid)
        if not any(p["id"] == pid for p in state.pages(jid)):
            raise Problem("Seite nicht gefunden.", 404)
        path = state.page_path(jid, pid)
        if not path.is_file():
            raise Problem("Seite nicht gefunden.", 404)
        return web.FileResponse(path, headers={"Content-Type": "image/jpeg"})

    async def document(request):
        row = state.row(request.match_info["job_id"])
        if row["status"] != "saved":
            raise Problem("Dokument ist noch nicht gespeichert.", 409)
        path = checked(state.archive / normalize_filename(row["filename"]), state.archive)
        if not path.is_file():
            raise Problem("Archivdatei nicht gefunden.", 404)
        disposition = "attachment" if request.query.get("download") == "1" else "inline"
        return web.FileResponse(path, headers={"Content-Type": "application/pdf",
            "Content-Disposition": disposition + "; filename*=UTF-8''" + quote(row["filename"], safe="")})

    async def migration_export(request):
        await body(request)
        async with state.mutex:
            if migration_status["export"]:
                return web.json_response(dict(migration_status))
            if migration_status["locked"] or state.active_scan is not None or state.saving or state.suggesting:
                raise Problem("Ein Vorgang läuft bereits; Datenübernahme wurde nicht begonnen.", 409)
            migration_status["locked"] = True
        try:
            if panel:
                await panel.stop()
            result = await asyncio.to_thread(export_state, state)
            migration_status["export"] = result
            return web.json_response(dict(migration_status))
        except MigrationError as exc:
            migration_status["error"] = exc.message
            raise Problem(exc.message, exc.status) from None
        except Exception:
            migration_status["error"] = "Datenübernahme nicht bestätigt. Bestehende Daten bleiben erhalten; App vor weiteren Scans neu starten."
            raise Problem(migration_status["error"], 503) from None

    async def cleanup(application):
        if panel:
            await panel.stop()
        tasks = list(state.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        state.db.close()

    async def startup(application):
        if panel:
            await panel.start()

    app.on_startup.append(startup)
    app.on_cleanup.append(cleanup)
    app.router.add_get("/api/status", status)
    app.router.add_post("/api/migration/export", migration_export)
    app.router.add_post("/api/jobs", create_job)
    app.router.add_post("/api/jobs/{job_id}/pages", add_page)
    app.router.add_post("/api/jobs/{job_id}/suggest", suggest)
    app.router.add_post("/api/jobs/{job_id}/save", save)
    app.router.add_get("/api/jobs/{job_id}/pages/{page_id}", preview)
    app.router.add_get("/api/jobs/{job_id}/file", document)
    return app
