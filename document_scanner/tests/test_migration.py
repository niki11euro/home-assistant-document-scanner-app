"""Synthetic local migration tests: no hardware, cloud or user documents."""
import io
import json
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import migration


def identifier():
    return str(uuid.uuid4())


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.data = self.root / "old-data"
        self.data.mkdir()
        self.share = self.root / "Privat"
        self.share.mkdir()
        self.archive = self.share / "Dokumente"
        self.archive.mkdir()
        (self.data / "jobs").mkdir()
        self.state = SimpleNamespace(data=self.data, archive=self.archive)
        self.db = sqlite3.connect(self.data / "jobs.sqlite3")
        self.addCleanup(self.db.close)
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE jobs(id TEXT PRIMARY KEY, request_id TEXT UNIQUE,
            status TEXT, filename TEXT, error TEXT, pending_request_id TEXT, created REAL);
          CREATE TABLE pages(id TEXT PRIMARY KEY, job_id TEXT, request_id TEXT UNIQUE);
          CREATE TABLE page_settings(page_id TEXT PRIMARY KEY, dpi INTEGER NOT NULL CHECK(dpi IN(200,300)));
          CREATE TABLE requests(id TEXT PRIMARY KEY, kind TEXT, job_id TEXT);
          CREATE TABLE panel_events(request_id TEXT PRIMARY KEY, target TEXT NOT NULL, status TEXT NOT NULL,
            job_id TEXT, error TEXT, created REAL NOT NULL);
        """)
        self.job = identifier()
        self.empty_job = identifier()
        self.pages = [identifier(), identifier(), identifier()]
        for job in [self.job, self.empty_job]:
            request_id = identifier()
            self.db.execute("INSERT INTO jobs VALUES(?,?,'ready',NULL,NULL,NULL,?)", (job, request_id, 1796500000))
            self.db.execute("INSERT INTO requests VALUES(?,'create',?)", (request_id, job))
            (self.data / "jobs" / job).mkdir()
        for index, page in enumerate(self.pages):
            request_id = identifier()
            self.db.execute("INSERT INTO pages VALUES(?,?,?)", (page, self.job, request_id))
            self.db.execute("INSERT INTO requests VALUES(?,'page',?)", (request_id, self.job))
            # First page intentionally has legacy implicit 300 dpi.
            if index:
                self.db.execute("INSERT INTO page_settings VALUES(?,?)", (page, 200 if index == 1 else 300))
            (self.data / "jobs" / self.job / (page + ".jpg")).write_bytes(b"synthetic-page-" + bytes([index]))
        self.db.commit()
        self.hp = {"owner_id": identifier(), "destinations": {"documents":
            "/WalkupScan/WalkupScanDestinations/" + identifier()}}
        (self.data / "hp_walkup.json").write_text(json.dumps(self.hp))
        # None of these files may be inspected or copied by the migration.
        (self.data / "options.json").write_text('{"api_token":"secret-not-for-export"}')
        (self.data / "credentials.env").write_text("SECRET=never-export")
        (self.data / "id_ed25519").write_text("PRIVATE KEY not-for-export")
        (self.archive / "Unchanged.pdf").write_bytes(b"synthetic-archive-retained-in-share")

    def new_data(self, name="new-data"):
        path = self.root / name
        path.mkdir()
        (path / "options.json").write_text('{"new_app_token":"stay-private-and-unchanged"}')
        return path

    def export(self):
        return migration.export_state(self.state)

    def session_table(self):
        self.db.execute("""CREATE TABLE panel_document_sessions(
            job_id TEXT PRIMARY KEY, phase TEXT NOT NULL, deadline REAL,
            error TEXT, updated REAL NOT NULL)""")
        self.db.commit()

    def rewrite(self, result, transform):
        path = self.share / result["filename"]
        with tarfile.open(path, "r:gz") as archive:
            entries = [(member, archive.extractfile(member).read()) for member in archive.getmembers()]
        entries = transform(entries)
        with tarfile.open(path, "w:gz") as archive:
            for member, content in entries:
                archive.addfile(member, io.BytesIO(content) if member.isfile() else None)

    def test_roundtrip_preserves_ids_mixed_dpi_ocr_hp_and_shared_archive(self):
        page = self.pages[0]
        (self.data / "jobs" / self.job / (page + ".txt")).write_text("Synthetic OCR")
        (self.data / "jobs" / self.job / (page + ".pdf")).write_bytes(b"synthetic-OCR-PDF")
        before_archive = (self.archive / "Unchanged.pdf").read_bytes()
        result = self.export()
        target = self.new_data()
        imported = migration.import_state(target, self.share, result["filename"], expected_sha256=result["sha256"])
        self.assertEqual((imported["job_count"], imported["page_count"]), (2, 3))
        self.assertFalse(imported["already_imported"])
        with sqlite3.connect(target / "jobs.sqlite3") as connection:
            self.assertEqual({row[0] for row in connection.execute("SELECT id FROM jobs")}, {self.job, self.empty_job})
            densities = connection.execute("SELECT COALESCE(s.dpi,300) FROM pages p LEFT JOIN page_settings s ON s.page_id=p.id ORDER BY p.rowid").fetchall()
            self.assertEqual(densities, [(300,), (200,), (300,)])
        self.assertEqual(json.loads((target / "hp_walkup.json").read_text()), self.hp)
        self.assertEqual((target / "jobs" / self.job / (page + ".txt")).read_text(), "Synthetic OCR")
        self.assertTrue((target / "jobs" / self.empty_job).is_dir())
        self.assertEqual((self.archive / "Unchanged.pdf").read_bytes(), before_archive)

    def test_credentials_runtime_options_and_unrelated_files_are_excluded(self):
        result = self.export()
        with tarfile.open(self.share / result["filename"], "r:gz") as archive:
            names = archive.getnames()
            combined = b"".join(archive.extractfile(member).read() for member in archive.getmembers())
        self.assertNotIn("options.json", names)
        self.assertNotIn("credentials.env", names)
        self.assertNotIn("id_ed25519", names)
        self.assertNotIn(b"secret-not-for-export", combined)
        self.assertNotIn(b"never-export", combined)
        target = self.new_data()
        options = (target / "options.json").read_bytes()
        migration.import_state(target, self.share, result["filename"], expected_sha256=result["sha256"])
        self.assertEqual((target / "options.json").read_bytes(), options)

    def test_export_uses_consistent_sqlite_backup_including_wal(self):
        result = self.export()
        target = self.new_data()
        migration.import_state(target, self.share, result["filename"])
        with sqlite3.connect(target / "jobs.sqlite3") as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM pages").fetchone()[0], 3)

    def test_roundtrip_preserves_collecting_and_review_document_sessions(self):
        self.session_table()
        expected = [(self.job, "collecting", 1796500060.5, None, 1796500000.5),
                    (self.empty_job, "needs_review", None, "Interrupted synthetic page", 1796500001.5)]
        self.db.executemany("INSERT INTO panel_document_sessions VALUES(?,?,?,?,?)", expected)
        self.db.commit()
        result = self.export()
        target = self.new_data()
        migration.import_state(target, self.share, result["filename"], expected_sha256=result["sha256"])
        with sqlite3.connect(target / "jobs.sqlite3") as connection:
            actual = connection.execute("SELECT * FROM panel_document_sessions ORDER BY job_id").fetchall()
        self.assertEqual(actual, sorted(expected))

    def test_document_sessions_reject_unknown_jobs_phases_and_invalid_times(self):
        self.session_table()
        valid = [self.job, "collecting", 1796500060.5, None, 1796500000.5]
        invalid = [
            (0, identifier()), (0, "not-a-uuid"), (1, "unexpected"),
            (2, None), (2, float("inf")), (2, -1), (2, "tomorrow"),
            (3, b"invalid-blob-error"), (4, float("inf")), (4, -1), (4, "today"),
        ]
        for field, value in invalid:
            with self.subTest(field=field, value=value):
                self.db.execute("DELETE FROM panel_document_sessions")
                row = list(valid)
                row[field] = value
                self.db.execute("INSERT INTO panel_document_sessions VALUES(?,?,?,?,?)", row)
                self.db.commit()
                with self.assertRaises(migration.MigrationError):
                    self.export()

    def test_document_session_terminal_deadline_and_extra_columns_are_rejected(self):
        self.session_table()
        self.db.execute("INSERT INTO panel_document_sessions VALUES(?,?,?,?,?)",
                        (self.job, "needs_review", 1796500060, None, 1796500000))
        self.db.commit()
        with self.assertRaises(migration.MigrationError):
            self.export()
        self.db.execute("DELETE FROM panel_document_sessions")
        self.db.execute("ALTER TABLE panel_document_sessions ADD COLUMN arbitrary_private_data TEXT")
        self.db.commit()
        with self.assertRaises(migration.MigrationError):
            self.export()

    def test_active_document_sessions_require_completion_before_export(self):
        self.session_table()
        for phase in ("scanning", "finalizing"):
            with self.subTest(phase=phase):
                self.db.execute("DELETE FROM panel_document_sessions")
                self.db.execute("INSERT INTO panel_document_sessions VALUES(?,?,?,?,?)",
                                (self.job, phase, None, None, 1796500000))
                self.db.commit()
                with self.assertRaisesRegex(migration.MigrationError, "Dokumentsitzung"):
                    self.export()

    def test_exact_export_checksum_is_required_when_supplied(self):
        result = self.export()
        target = self.new_data()
        with self.assertRaises(migration.MigrationError):
            migration.import_state(target, self.share, result["filename"], expected_sha256="0" * 64)
        self.assertEqual([path.name for path in target.iterdir()], ["options.json"])

    def test_tampered_page_is_rejected_before_publication(self):
        result = self.export()
        def tamper(entries):
            for member, content in entries:
                if member.name.endswith(".jpg"):
                    content = bytes([content[0] ^ 1]) + content[1:]
                    yield member, content
                else:
                    yield member, content
        self.rewrite(result, tamper)
        target = self.new_data()
        with self.assertRaises(migration.MigrationError):
            migration.import_state(target, self.share, result["filename"])
        self.assertEqual([path.name for path in target.iterdir()], ["options.json"])

    def test_unlisted_path_traversal_and_link_members_are_rejected(self):
        for index, name in enumerate(("../stolen", "options.json", "jobs.sqlite3")):
            with self.subTest(name=name):
                result = self.export()
                def attack(entries):
                    yield from entries
                    member = tarfile.TarInfo(name)
                    member.size = 0
                    if name == "jobs.sqlite3":
                        member.type = tarfile.SYMTYPE
                        member.linkname = "/outside"
                    yield member, b""
                self.rewrite(result, attack)
                target = self.new_data("attack-" + str(index))
                with self.assertRaises(migration.MigrationError):
                    migration.import_state(target, self.share, result["filename"])
                self.assertEqual([path.name for path in target.iterdir()], ["options.json"])
        self.assertFalse((self.root / "stolen").exists())

    def test_source_page_symlink_and_hp_extra_secret_field_fail_closed(self):
        page = self.data / "jobs" / self.job / (self.pages[0] + ".jpg")
        page.unlink()
        page.symlink_to(self.data / "options.json")
        with self.assertRaises(migration.MigrationError):
            self.export()
        page.unlink()
        page.write_bytes(b"synthetic")
        (self.data / "hp_walkup.json").write_text(json.dumps({**self.hp, "api_token": "secret"}))
        with self.assertRaises(migration.MigrationError):
            self.export()
        self.assertFalse(list(self.share.glob("*.partial")))

    def test_nonempty_target_and_symlink_archive_never_overwrite(self):
        result = self.export()
        target = self.new_data()
        sentinel = target / "jobs.sqlite3"
        sentinel.write_bytes(b"existing-user-data")
        with self.assertRaises(migration.MigrationError):
            migration.import_state(target, self.share, result["filename"])
        self.assertEqual(sentinel.read_bytes(), b"existing-user-data")
        alias = ".documente-umzug-" + identifier() + ".tar.gz"
        (self.share / alias).symlink_to(self.share / result["filename"])
        with self.assertRaises(OSError):
            migration.import_state(self.new_data("symlink-target"), self.share, alias)

    def test_completed_import_is_idempotent_without_replacing_files(self):
        result = self.export()
        target = self.new_data()
        migration.import_state(target, self.share, result["filename"], expected_sha256=result["sha256"])
        path = target / "jobs" / self.job / (self.pages[0] + ".jpg")
        inode = path.stat().st_ino
        second = migration.import_state(target, self.share, result["filename"], expected_sha256=result["sha256"])
        self.assertTrue(second["already_imported"])
        self.assertEqual(path.stat().st_ino, inode)

    def test_interrupted_publication_marker_blocks_retry_and_keeps_source(self):
        result = self.export()
        target = self.new_data()
        calls = []
        original = migration._publish_file
        def interrupted(source, destination):
            calls.append(destination)
            if len(calls) == 2:
                raise OSError("synthetic power failure")
            original(source, destination)
        with patch.object(migration, "_publish_file", side_effect=interrupted):
            with self.assertRaises(migration.MigrationError):
                migration.import_state(target, self.share, result["filename"])
        self.assertEqual(json.loads((target / migration.MARKER).read_text())["status"], "publishing")
        self.assertTrue((self.data / "jobs.sqlite3").is_file())
        with patch.object(migration, "_publish_file") as publish:
            with self.assertRaises(migration.MigrationError):
                migration.import_state(target, self.share, result["filename"])
            publish.assert_not_called()

    def test_filename_restrictions_and_declared_size_limit(self):
        result = self.export()
        for filename in ("../" + result["filename"], str(self.share / result["filename"]), "options.json"):
            with self.subTest(filename=filename), self.assertRaises(migration.MigrationError):
                migration.import_state(self.new_data("invalid-" + identifier()), self.share, filename)
        def inflate(entries):
            for member, content in entries:
                if member.name == migration.MANIFEST:
                    value = json.loads(content)
                    value["files"]["jobs.sqlite3"]["size"] = migration.MAX_TOTAL_BYTES
                    content = json.dumps(value).encode()
                    member.size = len(content)
                yield member, content
        self.rewrite(result, inflate)
        target = self.new_data("large-manifest")
        with self.assertRaises(migration.MigrationError):
            migration.import_state(target, self.share, result["filename"])
        self.assertEqual([path.name for path in target.iterdir()], ["options.json"])

    def test_extension_headers_are_rejected_before_auxiliary_payload_reads(self):
        import gzip
        result = self.export()
        with tarfile.open(self.share / result["filename"], "r:gz") as source:
            first = source.getmember(migration.MANIFEST)
            content = source.extractfile(first).read()
        # A GNU long-name header can otherwise cause tarfile to read its
        # declared payload internally before application-level validation.
        bad = tarfile.TarInfo("././@LongLink")
        bad.type = tarfile.GNUTYPE_LONGNAME
        bad.size = migration.MAX_FILE_BYTES + 1
        with gzip.open(self.share / result["filename"], "wb") as handle:
            handle.write(first.tobuf(format=tarfile.USTAR_FORMAT))
            handle.write(content)
            handle.write(b"\0" * ((-len(content)) % 512))
            handle.write(bad.tobuf(format=tarfile.GNU_FORMAT))
        target = self.new_data("extension-target")
        with self.assertRaises(migration.MigrationError):
            migration.import_state(target, self.share, result["filename"])
        self.assertEqual([path.name for path in target.iterdir()], ["options.json"])

    def test_share_change_between_hash_and_extraction_is_rejected(self):
        result = self.export()
        path = self.share / result["filename"]
        original = migration._digest
        def changed_after_hash(source, limit):
            digest = original(source, limit)
            if source == path:
                content = bytearray(path.read_bytes())
                content[-1] ^= 1
                path.write_bytes(content)
            return digest
        target = self.new_data("changed-share")
        with patch.object(migration, "_digest", side_effect=changed_after_hash):
            with self.assertRaises(migration.MigrationError):
                migration.import_state(target, self.share, result["filename"], expected_sha256=result["sha256"])
        self.assertEqual([entry.name for entry in target.iterdir()], ["options.json"])


if __name__ == "__main__":
    unittest.main()
