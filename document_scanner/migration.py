"""One-time, local transfer of this app's documents, never app credentials.

The caller stops the HP listener and prevents all document mutations before
calling ``export_state`` in a worker thread. ``import_state`` runs before the
normal State object is created. Neither function scans, uploads, calls AI or
contacts a network service. The transport remains in the existing private
share; it is not a public release artifact.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import uuid


MAX_TOTAL_BYTES = 5 * 1024**3
MAX_FILE_BYTES = 256 * 1024**2
MAX_DATABASE_BYTES = 64 * 1024**2
MAX_MANIFEST_BYTES = 16 * 1024**2
MAX_MEMBERS = 100000
RESERVE_BYTES = 32 * 1024**2
MARKER = ".documente-migration.json"
MANIFEST = "MANIFEST.json"
FILE_RE = re.compile(r"^\.documente-umzug-([0-9a-f-]{36})\.tar\.gz$")
UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
PAGE_RE = re.compile(rf"^jobs/({UUID_RE})/({UUID_RE})\.(jpg|pdf|txt)$")
URI_RE = re.compile(rf"^/WalkupScan/WalkupScanDestinations/({UUID_RE})$")
SCHEMA = {
    "jobs": ("id", "request_id", "status", "filename", "error", "pending_request_id", "created"),
    "pages": ("id", "job_id", "request_id"),
    "page_settings": ("page_id", "dpi"),
    "requests": ("id", "kind", "job_id"),
    "panel_events": ("request_id", "target", "status", "job_id", "error", "created"),
    "panel_document_sessions": ("job_id", "phase", "deadline", "error", "updated"),
}


class MigrationError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.message = message
        self.status = status


def _fail():
    raise MigrationError("Umzugsdatei ist ungültig oder unvollständig. Originalbestand bleibt erhalten.")


def _id(value):
    if not isinstance(value, str):
        _fail()
    try:
        if str(uuid.UUID(value)) != value:
            _fail()
    except ValueError:
        _fail()
    return value


def _root(value):
    path = Path(value)
    if path.is_symlink() or not path.is_dir():
        raise MigrationError("Privater Datenordner ist nicht verfügbar.")
    return path.resolve(strict=True)


def _open_regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    handle = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        handle.close()
        _fail()
    return handle


def _digest(path, limit=MAX_FILE_BYTES):
    digest, size = hashlib.sha256(), 0
    with _open_regular(path) as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            size += len(chunk)
            if size > limit:
                _fail()
            digest.update(chunk)
    return {"size": size, "sha256": digest.hexdigest()}


def _space(path, required):
    if required < 0 or shutil.disk_usage(path).free < required + RESERVE_BYTES:
        raise MigrationError("Nicht genügend freier Speicher für den Dokumentenumzug.", 507)


def _fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_json(path, payload):
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        _fsync_dir(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _relative(name):
    if not isinstance(name, str) or "\\" in name or str(PurePosixPath(name)) != name:
        _fail()
    if name not in ("jobs.sqlite3", "hp_walkup.json") and not PAGE_RE.fullmatch(name):
        _fail()
    return name


class _StrictTarInfo(tarfile.TarInfo):
    def _proc_member(self, archive):
        # Reject GNU/PAX/sparse/link headers before tarfile's normal parser
        # reads their auxiliary payloads. Checking getmembers() afterwards
        # would be too late for oversized extension records.
        if self.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
            _fail()
        if self.name == MANIFEST:
            if not 2 <= self.size <= MAX_MANIFEST_BYTES:
                _fail()
        else:
            _relative(self.name)
            if not 0 <= self.size <= MAX_FILE_BYTES:
                _fail()
        return super()._proc_member(archive)


def _hp_state(path):
    with _open_regular(path) as handle:
        raw = handle.read(65537)
    if len(raw) > 65536:
        _fail()
    try:
        value = json.loads(raw)
        if (set(value) != {"owner_id", "destinations"}
                or not isinstance(value["destinations"], dict)
                or not set(value["destinations"]).issubset({"documents", "lexware"})):
            _fail()
        _id(value["owner_id"])
        if not all(isinstance(uri, str) and URI_RE.fullmatch(uri)
                   for uri in value["destinations"].values()):
            _fail()
    except (ValueError, TypeError, KeyError):
        _fail()


def _database(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_DATABASE_BYTES:
        _fail()
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA trusted_schema=OFF")
        if connection.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok":
            _fail()
        objects = connection.execute("SELECT type,name,sql FROM sqlite_master").fetchall()
        tables = {row[1] for row in objects if row[0] == "table"}
        if (not {"jobs", "pages", "requests"}.issubset(tables)
                or not tables.issubset(SCHEMA)
                or any(row[0] not in {"table", "index"} for row in objects)
                or any(row[0] == "index" and row[2] is not None for row in objects)):
            _fail()
        for table in tables:
            columns = tuple(row[1] for row in connection.execute("PRAGMA table_info(" + table + ")"))
            if columns != SCHEMA[table]:
                _fail()
        jobs = connection.execute("SELECT * FROM jobs").fetchall()
        pages = connection.execute("SELECT * FROM pages").fetchall()
        if len(jobs) > 2000 or len(pages) > 60000:
            _fail()
        job_ids = {_id(row["id"]) for row in jobs}
        page_ids = {_id(row["id"]) for row in pages}
        for row in jobs:
            _id(row["request_id"])
            if row["pending_request_id"] is not None:
                _id(row["pending_request_id"])
            if row["status"] not in {"ready", "error", "saved"}:
                raise MigrationError("Ein Dokument ist noch in Bearbeitung. Umzug erst nach Abschluss starten.")
            filename = row["filename"]
            if filename is not None and (not isinstance(filename, str) or len(filename) > 300
                    or filename in {"", ".", ".."} or "/" in filename or "\\" in filename
                    or "\x00" in filename or not filename.lower().endswith(".pdf")):
                _fail()
            if not isinstance(row["created"], (int, float)) or not math.isfinite(row["created"]):
                _fail()
        allowed = {"jobs.sqlite3", "hp_walkup.json"}
        required = {"jobs.sqlite3"}
        for row in pages:
            _id(row["request_id"])
            if row["job_id"] not in job_ids:
                _fail()
            prefix = "jobs/" + row["job_id"] + "/" + row["id"]
            required.add(prefix + ".jpg")
            allowed.update(prefix + suffix for suffix in (".jpg", ".pdf", ".txt"))
        for row in connection.execute("SELECT * FROM requests"):
            _id(row["id"])
            if row["kind"] not in {"create", "page"} or row["job_id"] not in job_ids:
                _fail()
        if "page_settings" in tables:
            for row in connection.execute("SELECT * FROM page_settings"):
                if row["page_id"] not in page_ids or type(row["dpi"]) is not int or row["dpi"] not in {200, 300}:
                    _fail()
        if "panel_events" in tables:
            for row in connection.execute("SELECT * FROM panel_events"):
                _id(row["request_id"])
                if row["job_id"] is not None:
                    _id(row["job_id"])
                if row["target"] not in {"documents", "lexware"} or row["status"] in {"accepted", "running"}:
                    raise MigrationError("Ein Druckerauftrag ist noch nicht abgeschlossen. Umzug später erneut starten.")
        if "panel_document_sessions" in tables:
            for row in connection.execute("SELECT * FROM panel_document_sessions"):
                _id(row["job_id"])
                if (row["job_id"] not in job_ids
                        or row["phase"] not in {"collecting", "scanning", "finalizing", "needs_review", "saved"}
                        or type(row["updated"]) not in {int, float}
                        or not math.isfinite(row["updated"]) or row["updated"] < 0
                        or (row["error"] is not None and not isinstance(row["error"], str))):
                    _fail()
                deadline = row["deadline"]
                if row["phase"] in {"collecting", "scanning"}:
                    if deadline is not None and (type(deadline) not in {int, float}
                            or not math.isfinite(deadline) or deadline < 0):
                        _fail()
                    if row["phase"] == "collecting" and deadline is None:
                        _fail()
                elif deadline is not None:
                    _fail()
                if row["phase"] in {"scanning", "finalizing"}:
                    raise MigrationError("Eine Drucker-Dokumentsitzung wird noch verarbeitet. Umzug nach Abschluss starten.")
        return {"job_count": len(jobs), "page_count": len(pages),
                "job_ids": sorted(job_ids), "allowed": allowed, "required": required}
    except sqlite3.Error:
        _fail()
    finally:
        connection.close()


def _source_paths(data, snapshot, info):
    paths = {"jobs.sqlite3": snapshot}
    jobs = data / "jobs"
    if jobs.is_symlink() or not jobs.is_dir():
        _fail()
    for folder in jobs.iterdir():
        if folder.is_symlink() or not folder.is_dir() or folder.name not in info["job_ids"]:
            _fail()
        for child in folder.iterdir():
            name = child.relative_to(data).as_posix()
            if child.is_symlink() or not child.is_file() or name not in info["allowed"]:
                _fail()
            paths[name] = child
    hp = data / "hp_walkup.json"
    if hp.exists() or hp.is_symlink():
        _hp_state(hp)
        paths["hp_walkup.json"] = hp
    if not info["required"].issubset(paths):
        _fail()
    return paths


def _add_file(archive, name, path, expected):
    # Hash the bytes again while tarring, so a concurrent file change cannot
    # leave a manifest that describes different bytes.
    with _open_regular(path) as handle:
        descriptor = tarfile.TarInfo(name)
        descriptor.size, descriptor.mode = expected["size"], 0o600
        descriptor.mtime = 0
        digest = hashlib.sha256()

        class Reader:
            def read(self, size):
                chunk = handle.read(size)
                digest.update(chunk)
                return chunk

        archive.addfile(descriptor, Reader())
        if handle.read(1) or digest.hexdigest() != expected["sha256"]:
            raise MigrationError("Dokumentbestand hat sich während des Exports geändert. Bitte erneut prüfen.")


def export_state(state):
    """Export only journaled document data. Call under a mutation/HP lock.

    A new read-only connection makes this safe to use with asyncio.to_thread;
    the live State.db connection is never used across threads.
    """
    if (getattr(state, "active_scan", None) is not None
            or getattr(state, "saving", None) or getattr(state, "suggesting", None)):
        raise MigrationError("Ein Dokument ist noch in Bearbeitung. Umzug erst nach Abschluss starten.")
    data = _root(state.data)
    share = _root(Path(state.archive).parent)
    database = data / "jobs.sqlite3"
    if database.is_symlink() or not database.is_file():
        _fail()
    _space(data, min(database.stat().st_size * 2, MAX_DATABASE_BYTES * 2))
    filename = ".documente-umzug-" + str(uuid.uuid4()) + ".tar.gz"
    final = share / filename
    temporary = share / (filename + ".partial")
    published, completed = False, False
    try:
        with tempfile.TemporaryDirectory(prefix=".documente-export-", dir=data) as temp:
            snapshot = Path(temp) / "jobs.sqlite3"
            source = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
            target = sqlite3.connect(snapshot)
            try:
                size = source.execute("PRAGMA page_count").fetchone()[0] * source.execute("PRAGMA page_size").fetchone()[0]
                if size > MAX_DATABASE_BYTES:
                    _fail()
                source.backup(target)
                target.execute("PRAGMA journal_mode=DELETE")
                target.commit()
            finally:
                source.close()
                target.close()
            snapshot.chmod(0o600)
            info = _database(snapshot)
            paths = _source_paths(data, snapshot, info)
            if len(paths) > MAX_MEMBERS:
                _fail()
            entries = {name: _digest(path, MAX_DATABASE_BYTES if name == "jobs.sqlite3" else MAX_FILE_BYTES)
                       for name, path in paths.items()}
            total = sum(entry["size"] for entry in entries.values())
            if total > MAX_TOTAL_BYTES:
                _fail()
            _space(share, total + 1024 * 1024)
            manifest = {"format": "private-document-scanner", "version": 1,
                        "job_count": info["job_count"], "page_count": info["page_count"], "files": entries}
            encoded = json.dumps(manifest, sort_keys=True).encode("utf-8")
            if len(encoded) > MAX_MANIFEST_BYTES:
                _fail()
            fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                with tarfile.open(fileobj=handle, mode="w:gz", format=tarfile.USTAR_FORMAT) as archive:
                    member = tarfile.TarInfo(MANIFEST)
                    member.size, member.mode, member.mtime = len(encoded), 0o600, 0
                    import io
                    archive.addfile(member, io.BytesIO(encoded))
                    for name in sorted(paths):
                        _add_file(archive, name, paths[name], entries[name])
                handle.flush()
                os.fsync(handle.fileno())
            os.link(temporary, final, follow_symlinks=False)
            published = True
            _fsync_dir(share)
            result = _digest(final, MAX_TOTAL_BYTES + MAX_MANIFEST_BYTES)
            completed = True
            return {"filename": filename, "sha256": result["sha256"], "bytes": result["size"],
                    "job_count": info["job_count"], "page_count": info["page_count"]}
    finally:
        temporary.unlink(missing_ok=True)
        if published and not completed:
            final.unlink(missing_ok=True)


def _manifest(member, archive):
    if (member.name != MANIFEST or not member.isfile() or member.pax_headers
            or member.size > MAX_MANIFEST_BYTES or member.size < 2):
        _fail()
    raw = archive.extractfile(member).read(MAX_MANIFEST_BYTES + 1)
    try:
        value = json.loads(raw)
        if (set(value) != {"format", "version", "job_count", "page_count", "files"}
                or value["format"] != "private-document-scanner" or type(value["version"]) is not int or value["version"] != 1
                or type(value["job_count"]) is not int or type(value["page_count"]) is not int
                or not isinstance(value["files"], dict) or not 1 <= len(value["files"]) <= MAX_MEMBERS):
            _fail()
        total = 0
        for name, entry in value["files"].items():
            _relative(name)
            if (not isinstance(entry, dict) or set(entry) != {"size", "sha256"}
                    or type(entry["size"]) is not int or not 0 <= entry["size"] <= MAX_FILE_BYTES
                    or not isinstance(entry["sha256"], str)
                    or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])):
                _fail()
            total += entry["size"]
        if total > MAX_TOTAL_BYTES or "jobs.sqlite3" not in value["files"]:
            _fail()
        if value["files"]["jobs.sqlite3"]["size"] > MAX_DATABASE_BYTES:
            _fail()
        return value, total
    except (ValueError, TypeError, KeyError):
        _fail()


def _publish_file(source, destination):
    os.link(source, destination, follow_symlinks=False)  # Atomic no-overwrite publication.


def _copy_transport(source, destination, expected_sha256):
    # Validate a private copy rather than reopening an authenticated share
    # path for extraction: another share writer must not be able to replace
    # the archive between the checksum check and the import.
    total, digest = 0, hashlib.sha256()
    _space(destination.parent, source.stat().st_size)
    with _open_regular(source) as content:
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            for chunk in iter(lambda: content.read(1024 * 1024), b""):
                total += len(chunk)
                if total > MAX_TOTAL_BYTES + MAX_MANIFEST_BYTES:
                    _fail()
                digest.update(chunk)
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    if digest.hexdigest() != expected_sha256:
        raise MigrationError("Die Umzugsdatei hat sich während der Prüfung geändert. Es wurde nichts übernommen.")


def import_state(data_dir, share_path, filename, *, expected_sha256=None):
    """Import once into a new app's empty /data; never overwrite existing work.

    ``share_path`` is the existing private parent folder, normally /share/Privat.
    Supplying the export response's ``expected_sha256`` binds the import to that
    exact archive. Without it, hashes detect corruption but do not authenticate
    another writer with access to the existing share.
    """
    data, share = _root(data_dir), _root(share_path)
    match = FILE_RE.fullmatch(filename) if isinstance(filename, str) else None
    if not match:
        _fail()
    _id(match.group(1))
    archive_path = share / filename
    checksum = _digest(archive_path, MAX_TOTAL_BYTES + MAX_MANIFEST_BYTES)["sha256"]
    if expected_sha256 is not None and (not isinstance(expected_sha256, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256) or expected_sha256 != checksum):
        raise MigrationError("Die Umzugsdatei stimmt nicht mit dem bestätigten Export überein.")
    marker = data / MARKER
    if marker.exists() or marker.is_symlink():
        if marker.is_symlink() or marker.stat().st_size > MAX_MANIFEST_BYTES:
            _fail()
        try:
            previous = json.loads(marker.read_text())
        except (ValueError, OSError):
            _fail()
        if (not isinstance(previous, dict) or previous.get("status") != "complete"
                or previous.get("archive_sha256") != checksum):
            raise MigrationError("Ein Dokumentenumzug wurde unterbrochen. Original-App unverändert lassen und Status prüfen.")
        current = _database(data / "jobs.sqlite3")
        _source_paths(data, data / "jobs.sqlite3", current)
        return {"filename": filename, "sha256": checksum, "already_imported": True,
                "job_count": current["job_count"], "page_count": current["page_count"]}
    for path in data.iterdir():
        if path.name != "options.json" or path.is_symlink() or not path.is_file():
            raise MigrationError("Ziel-App enthält bereits Daten. Es wird nichts überschrieben.")
    staging = Path(tempfile.mkdtemp(prefix=".documente-import-", dir=data))
    publishing = False
    try:
        transport = staging / "transport.tar.gz"
        _copy_transport(archive_path, transport, checksum)
        with _open_regular(transport) as source, tarfile.open(fileobj=source, mode="r|gz", tarinfo=_StrictTarInfo) as archive:
            first = archive.next()
            if first is None:
                _fail()
            manifest, total = _manifest(first, archive)
            _space(data, total)
            seen = set()
            while True:
                member = archive.next()
                if member is None:
                    break
                name = _relative(member.name)
                if (name in seen or name not in manifest["files"] or not member.isfile()
                        or member.pax_headers or member.issparse()):
                    _fail()
                expected = manifest["files"][name]
                if member.size != expected["size"]:
                    _fail()
                seen.add(name)
                destination = staging / name
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                digest, written = hashlib.sha256(), 0
                fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as handle, archive.extractfile(member) as content:
                    for chunk in iter(lambda: content.read(1024 * 1024), b""):
                        written += len(chunk)
                        if written > expected["size"]:
                            _fail()
                        digest.update(chunk)
                        handle.write(chunk)
                    handle.flush()
                    os.fsync(handle.fileno())
                if written != expected["size"] or digest.hexdigest() != expected["sha256"]:
                    _fail()
            if seen != set(manifest["files"]):
                _fail()
        info = _database(staging / "jobs.sqlite3")
        if (info["job_count"] != manifest["job_count"] or info["page_count"] != manifest["page_count"]
                or not info["required"].issubset(seen) or not seen.issubset(info["allowed"])):
            _fail()
        if "hp_walkup.json" in seen:
            _hp_state(staging / "hp_walkup.json")
        metadata = {"status": "publishing", "archive_sha256": checksum, "filename": filename,
                    "job_count": info["job_count"], "page_count": info["page_count"],
                    "files": manifest["files"]}
        _atomic_json(marker, metadata)
        publishing = True
        jobs_dir = data / "jobs"
        jobs_dir.mkdir(mode=0o700)
        for job_id in info["job_ids"]:
            (jobs_dir / job_id).mkdir(mode=0o700)
        for name in sorted(seen):
            _publish_file(staging / name, data / name)
        for folder in [jobs_dir / job_id for job_id in info["job_ids"]] + [jobs_dir, data]:
            _fsync_dir(folder)
        metadata["status"] = "complete"
        _atomic_json(marker, metadata)
        return {"filename": filename, "sha256": checksum, "already_imported": False,
                "job_count": info["job_count"], "page_count": info["page_count"]}
    except (OSError, sqlite3.Error, tarfile.TarError, EOFError) as exc:
        if publishing:
            raise MigrationError("Dokumentenumzug wurde unterbrochen. Original-App unverändert lassen und Status prüfen.") from exc
        raise MigrationError("Dokumentenumzug konnte nicht geprüft werden. Originalbestand bleibt erhalten.") from exc
    finally:
        # A published file is its own hard link, independent of this staging
        # name. The marker deliberately blocks automatic retry after a crash.
        shutil.rmtree(staging)
