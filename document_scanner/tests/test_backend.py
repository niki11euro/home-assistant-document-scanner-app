"""Synthetic tests only: no physical scanner, cloud request, or user document."""
import asyncio
import io
import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend


def rid():
    return str(uuid.uuid4())


def jpeg(size=(40, 60)):
    stream = io.BytesIO()
    Image.new("RGB", size, "white").save(stream, "JPEG")
    return stream.getvalue()


class FakeScanner:
    def __init__(self):
        self.calls = 0
        self.error = None
        self.gate = None
        self.payload = jpeg()

    async def scan_page(self):
        self.calls += 1
        if self.gate:
            await self.gate.wait()
        if self.error:
            raise self.error
        return self.payload


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.settings = {"data_dir": str(root / "data"), "archive_dir": str(root / "archive"),
                         "min_free_mb": 0, "scan_enabled": True, "ai_enabled": True, "scan_resolution": 200}
        self.scanner = FakeScanner()
        self.ai_calls = 0
        self.ai_error = False
        async def ai(text, settings):
            self.ai_calls += 1
            if self.ai_error:
                raise RuntimeError("secret-should-never-be-shown")
            return {"date": "2026-12-03", "sender": "Absender", "type": "Brief", "subject": "Test"}
        self.ai = ai
        await self.open_client()

    async def open_client(self):
        self.app = backend.create_app(self.settings, scanner_factory=lambda settings: self.scanner, ai=self.ai,
                                      allow_test_loopback=True)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.state = self.app["state"]
        self.csrf = (await (await self.client.get("/api/status")).json())["csrf"]

    async def post(self, url, data, **headers):
        return await self.client.post(url, json=data, headers={"X-CSRF-Token": self.csrf, **headers})

    async def draft(self, request_id=None):
        response = await self.post("/api/jobs", {"request_id": request_id or rid()})
        self.assertIn(response.status, (200, 201))
        return (await response.json())["job"]

    async def page(self, job, request_id=None):
        response = await self.post(f"/api/jobs/{job['id']}/pages", {"request_id": request_id or rid()})
        self.assertEqual(response.status, 202, await response.text())
        if self.state.tasks:
            await asyncio.gather(*list(self.state.tasks))
        return self.state.job(job["id"])

    def legacy_page(self, job, size=(300, 450)):
        page_id = rid()
        path = self.state.page_path(job["id"], page_id)
        path.write_bytes(jpeg(size))
        # Preserve compatibility with the three-column INSERT used by earlier versions.
        self.state.db.execute("INSERT INTO pages VALUES(?,?,?)", (page_id, job["id"], rid()))
        self.state.db.commit()
        return path

    async def test_startup_status_draft_have_no_scanner_or_ai_side_effect(self):
        status = await (await self.client.get("/api/status")).json()
        self.assertEqual(status["scan_resolution"], 200)
        job = await self.draft()
        self.assertEqual(job["status"], "ready")
        self.assertEqual(job["pages"], [])
        self.assertEqual(job["request_id"], job["create_request_id"])
        self.assertEqual((self.scanner.calls, self.ai_calls), (0, 0))

    async def test_create_idempotence_and_operation_scope(self):
        request_id = rid()
        first = await self.draft(request_id)
        second = await self.draft(request_id)
        self.assertEqual(first["id"], second["id"])
        response = await self.post(f"/api/jobs/{first['id']}/pages", {"request_id": request_id})
        self.assertEqual(response.status, 409)
        self.assertEqual(self.scanner.calls, 0)

    async def test_migration_export_is_explicit_and_locks_new_mutations(self):
        job = await self.page(await self.draft())
        before = self.state.job(job["id"])
        response = await self.client.post("/api/migration/export", json={})
        self.assertEqual(response.status, 403)
        self.assertFalse((await (await self.client.get("/api/status")).json())["migration"]["locked"])
        response = await self.post("/api/migration/export", {})
        self.assertEqual(response.status, 200, await response.text())
        result = await response.json()
        self.assertTrue(result["locked"])
        self.assertEqual(result["export"]["job_count"], 1)
        self.assertEqual(result["export"]["page_count"], 1)
        self.assertEqual(self.state.job(job["id"]), before)
        again = await (await self.post("/api/migration/export", {})).json()
        self.assertEqual(again["export"], result["export"])
        response = await self.post(f"/api/jobs/{job['id']}/pages", {"request_id": rid()})
        self.assertEqual(response.status, 409)
        self.assertEqual(self.scanner.calls, 1)

    async def test_migration_export_rejects_an_active_scan(self):
        self.scanner.gate = asyncio.Event()
        job = await self.draft()
        response = await self.post(f"/api/jobs/{job['id']}/pages", {"request_id": rid()})
        self.assertEqual(response.status, 202)
        response = await self.post("/api/migration/export", {})
        self.assertEqual(response.status, 409)
        self.assertFalse((await (await self.client.get("/api/status")).json())["migration"]["locked"])
        self.scanner.gate.set()
        await asyncio.gather(*list(self.state.tasks))

    async def test_resolution_option_rejects_unsupported_or_non_integer_values(self):
        for value in (75, 150, 600, 0, "200", True, None):
            with self.subTest(value=value), self.assertRaises(backend.Problem):
                backend.create_app({**self.settings, "scan_resolution": value},
                                   scanner_factory=lambda settings: self.scanner, ai=self.ai)

    async def test_mixed_page_dpi_survives_restart_and_preserves_physical_pdf_size(self):
        job = await self.draft()
        legacy = self.legacy_page(job, (2480, 3508))
        legacy_bytes = legacy.read_bytes()
        self.scanner.payload = jpeg((1654, 2339))
        job = await self.page(job)
        self.state.settings["scan_resolution"] = 300
        self.scanner.payload = jpeg((2480, 3508))
        job = await self.page(job)
        self.assertEqual([p["dpi"] for p in job["pages"]], [300, 200, 300])

        await self.client.close()
        await self.open_client()
        status = await (await self.client.get("/api/status")).json()
        self.assertEqual(status["scan_resolution"], 200)
        restored = next(j for j in status["jobs"] if j["id"] == job["id"])
        self.assertEqual([p["dpi"] for p in restored["pages"]], [300, 200, 300])
        response = await self.post(f"/api/jobs/{job['id']}/save", {"filename": "Gemischte Aufloesungen"})
        self.assertEqual(response.status, 200, await response.text())
        path = self.state.archive / "Gemischte_Aufloesungen.pdf"
        saved_pdf = path.read_bytes()
        pages = PdfReader(io.BytesIO(saved_pdf)).pages
        self.assertEqual(len(pages), 3)
        for page in pages:
            self.assertAlmostEqual(float(page.mediabox.width), 595, delta=1)
            self.assertAlmostEqual(float(page.mediabox.height), 842, delta=1)

        await self.client.close()
        await self.open_client()
        self.assertEqual(path.read_bytes(), saved_pdf)
        self.assertEqual(legacy.read_bytes(), legacy_bytes)
        self.assertEqual(self.state.job(job["id"])["status"], "saved")
        self.assertEqual(self.scanner.calls, 2)
        self.assertEqual(self.ai_calls, 0)

    async def test_legacy_database_adds_metadata_table_without_rewriting_saved_pdf(self):
        job = await self.draft()
        legacy = self.legacy_page(job)
        legacy_bytes = legacy.read_bytes()
        response = await self.post(f"/api/jobs/{job['id']}/save", {"filename": "Bestehendes Dokument"})
        self.assertEqual(response.status, 200, await response.text())
        path = self.state.archive / "Bestehendes_Dokument.pdf"
        saved_pdf = path.read_bytes()
        await self.client.close()
        old_db = sqlite3.connect(Path(self.settings["data_dir"]) / "jobs.sqlite3")
        try:
            old_db.execute("DROP TABLE page_settings")
            old_db.commit()
        finally:
            old_db.close()

        await self.open_client()

        self.assertEqual(self.state.job(job["id"])["pages"][0]["dpi"], 300)
        self.assertEqual(self.state.job(job["id"])["status"], "saved")
        self.assertEqual(path.read_bytes(), saved_pdf)
        self.assertEqual(legacy.read_bytes(), legacy_bytes)
        self.assertEqual([r[1] for r in self.state.db.execute("PRAGMA table_info(pages)")],
                         ["id", "job_id", "request_id"])
        self.assertEqual((self.scanner.calls, self.ai_calls), (0, 0))

    async def test_ocr_uses_page_dpi_and_reuses_existing_ocr_pdfs(self):
        job = await self.draft()
        self.legacy_page(job)
        self.scanner.payload = jpeg((200, 300))
        job = await self.page(job)
        calls = []

        async def fake_tesseract(*args, **kwargs):
            dpi = int(args[args.index("--dpi") + 1])
            calls.append(dpi)
            output = Path(args[2])
            output.with_suffix(".txt").write_text("Synthetischer Text", encoding="utf-8")
            with Image.open(args[1]) as image:
                image.save(output.with_suffix(".pdf"), format="PDF", resolution=dpi)

            class Process:
                async def wait(self):
                    return 0
            return Process()

        with patch.object(backend.asyncio, "create_subprocess_exec", side_effect=fake_tesseract):
            text = await self.state.ocr(job["id"])
        self.assertEqual(calls, [300, 200])
        self.assertIn("Synthetischer Text", text)
        cached = [self.state.page_path(job["id"], p["id"], ".pdf") for p in job["pages"]]
        original_pdfs = [p.read_bytes() for p in cached]
        for pdf in original_pdfs:
            page = PdfReader(io.BytesIO(pdf)).pages[0]
            self.assertAlmostEqual(float(page.mediabox.width), 72, places=2)
            self.assertAlmostEqual(float(page.mediabox.height), 108, places=2)

        await self.client.close()
        await self.open_client()
        with patch.object(backend.asyncio, "create_subprocess_exec", side_effect=AssertionError("OCR already cached")):
            await self.state.ocr(job["id"])
        self.assertEqual([p.read_bytes() for p in cached], original_pdfs)
        self.assertEqual(self.ai_calls, 0)

    async def test_page_and_dpi_metadata_are_committed_together(self):
        job = await self.draft()
        self.state.db.executescript("""CREATE TRIGGER reject_test_metadata BEFORE INSERT ON page_settings
            BEGIN SELECT RAISE(ABORT, 'synthetic metadata failure'); END;""")
        request_id = rid()
        job = await self.page(job, request_id)
        self.assertEqual(job["status"], "error")
        self.assertEqual(job["pages"], [])
        self.assertEqual(self.state.db.execute("SELECT COUNT(*) FROM page_settings").fetchone()[0], 0)
        replay = await self.page(job, request_id)
        self.assertEqual(replay["pages"], [])
        self.assertEqual(self.scanner.calls, 1)

    async def test_page_replay_never_rescans(self):
        job = await self.draft()
        request_id = rid()
        job = await self.page(job, request_id)
        replay = await self.page(job, request_id)
        self.assertEqual(self.scanner.calls, 1)
        self.assertEqual(len(replay["pages"]), 1)
        self.assertEqual(replay["pages"][0]["request_id"], request_id)
        other = await self.draft()
        response = await self.post(f"/api/jobs/{other['id']}/pages", {"request_id": request_id})
        self.assertEqual(response.status, 409)

    async def test_only_one_scan_and_persisted_pending_id(self):
        self.scanner.gate = asyncio.Event()
        first, second = await self.draft(), await self.draft()
        request_id = rid()
        response = await self.post(f"/api/jobs/{first['id']}/pages", {"request_id": request_id})
        self.assertEqual(response.status, 202)
        status = await (await self.client.get("/api/status")).json()
        self.assertTrue(status["busy"])
        self.assertEqual(self.state.job(first["id"])["pending_request_id"], request_id)
        response = await self.post(f"/api/jobs/{second['id']}/pages", {"request_id": rid()})
        self.assertEqual(response.status, 409)
        replay = await self.post(f"/api/jobs/{first['id']}/pages", {"request_id": request_id})
        self.assertEqual(replay.status, 202)
        self.scanner.gate.set()
        await asyncio.gather(*list(self.state.tasks))
        self.assertEqual(self.scanner.calls, 1)

    async def test_scan_timeout_error_and_restart_replay(self):
        job = await self.draft()
        request_id = rid()
        self.scanner.error = asyncio.TimeoutError()
        job = await self.page(job, request_id)
        self.assertEqual(job["status"], "error")
        self.assertEqual(job["pending_request_id"], request_id)
        await self.client.close()
        await self.open_client()
        job = await self.page(job, request_id)
        self.assertEqual(job["status"], "error")
        self.assertEqual(self.scanner.calls, 1)
        self.assertNotIn("TimeoutError", job["error"])

    async def test_restart_marks_accepted_scan_uncertain_without_network(self):
        job = await self.draft()
        request_id = rid()
        self.state.db.execute("INSERT INTO requests VALUES(?,'page',?)", (request_id, job["id"]))
        self.state.db.execute("UPDATE jobs SET status='scanning',pending_request_id=? WHERE id=?", (request_id, job["id"]))
        self.state.db.commit()
        await self.client.close()
        await self.open_client()
        result = await self.page(job, request_id)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["pending_request_id"], request_id)
        self.assertEqual(self.scanner.calls, 0)

    async def test_csrf_origin_and_untrusted_forwarded_host(self):
        response = await self.client.post("/api/jobs", json={"request_id": rid()})
        self.assertEqual(response.status, 403)
        response = await self.post("/api/jobs", {"request_id": rid()}, Origin="https://evil.invalid")
        self.assertEqual(response.status, 403)
        response = await self.post("/api/jobs", {"request_id": rid()}, Origin="https://evil.invalid", **{"X-Forwarded-Host": "evil.invalid"})
        self.assertEqual(response.status, 403)

    async def test_production_peer_guard_ignores_spoofed_headers(self):
        root = Path(self.temp.name).resolve() / "production"
        settings = {**self.settings, "data_dir": str(root / "data"), "archive_dir": str(root / "archive")}
        app = backend.create_app(settings, scanner_factory=lambda settings: self.scanner, ai=self.ai)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        for path in ("/api/status", "/api/jobs/anything/file"):
            response = await client.get(path, headers={"X-Forwarded-For": "172.30.32.2", "X-Real-IP": "172.30.32.2"})
            self.assertEqual(response.status, 403)
            self.assertNotIn("csrf", await response.text())

    async def test_filename_boundaries(self):
        for value in ("../secret", "/etc/passwd", "a\\b", "CON", "con.pdf", "LPT1.pdf", "COM¹.pdf", "a\x00b", ".hidden", "x:", "a" * 181):
            with self.subTest(value=value), self.assertRaises(backend.Problem):
                backend.normalize_filename(value)
        self.assertEqual(backend.normalize_filename(" Brief für mich.PDF "), "Brief_für_mich.pdf")

    async def test_guid_path_and_symlink_boundaries(self):
        job = await self.page(await self.draft())
        for path in ("../oops", "/etc/passwd", "not-guid"):
            response = await self.post(f"/api/jobs/{path}/save", {"filename": "test.pdf"})
            self.assertIn(response.status, (400, 404))
        pid = job["pages"][0]["id"]
        page_path = self.state.page_path(job["id"], pid)
        page_path.unlink()
        outside = Path(self.temp.name) / "outside"
        outside.write_text("private")
        page_path.symlink_to(outside)
        response = await self.client.get(f"/api/jobs/{job['id']}/pages/{pid}")
        self.assertEqual(response.status, 400)
        self.assertNotIn("private", await response.text())

    async def test_symlink_ancestor_for_storage_is_rejected(self):
        root = Path(self.temp.name).resolve()
        real = root / "real"
        real.mkdir()
        link = root / "linked"
        link.symlink_to(real, target_is_directory=True)
        with self.assertRaises(backend.Problem):
            backend.make_root(link / "nested" / "archive")
        self.assertFalse((real / "nested").exists())

    async def test_manual_multipage_save_download_and_idempotence(self):
        job = await self.page(await self.draft())
        job = await self.page(job)
        response = await self.post(f"/api/jobs/{job['id']}/save", {"filename": "Test Dokument"})
        self.assertEqual(response.status, 200, await response.text())
        result = (await response.json())["job"]
        self.assertEqual(result["status"], "saved")
        path = self.state.archive / "Test_Dokument.pdf"
        self.assertEqual(len(PdfReader(path).pages), 2)
        download = await self.client.get(f"/api/jobs/{job['id']}/file?download=1")
        self.assertEqual(download.status, 200)
        self.assertTrue(download.headers["Content-Disposition"].startswith("attachment"))
        response = await self.post(f"/api/jobs/{job['id']}/save", {"filename": "different"})
        self.assertEqual((await response.json())["job"]["filename"], "Test_Dokument.pdf")
        self.assertFalse((self.state.archive / "different.pdf").exists())
        self.assertEqual(self.ai_calls, 0)

    async def test_created_at_and_saved_document_survive_restart(self):
        with patch.object(backend.time, "time", return_value=1700000000):
            job = await self.draft()
        self.assertEqual(job["created_at"], "2023-11-14T22:13:20Z")
        job = await self.page(job)
        response = await self.post(f"/api/jobs/{job['id']}/save", {"filename": "Persistentes Testdokument"})
        self.assertEqual(response.status, 200, await response.text())
        before_status = await (await self.client.get("/api/status")).json()
        before = next(j for j in before_status["jobs"] if j["id"] == job["id"])
        self.assertEqual(before["status"], "saved")
        self.assertEqual(before["created_at"], job["created_at"])
        download = await self.client.get(f"/api/jobs/{job['id']}/file")
        self.assertEqual(download.status, 200)
        original_pdf = await download.read()

        await self.client.close()
        await self.open_client()

        after_status = await (await self.client.get("/api/status")).json()
        after = next(j for j in after_status["jobs"] if j["id"] == job["id"])
        self.assertEqual(after["status"], "saved")
        self.assertEqual(after["created_at"], before["created_at"])
        self.assertEqual(after["filename"], before["filename"])
        self.assertEqual(after["pages"], before["pages"])
        download = await self.client.get(f"/api/jobs/{job['id']}/file")
        self.assertEqual(download.status, 200)
        self.assertEqual(await download.read(), original_pdf)
        self.assertEqual(self.scanner.calls, 1)
        self.assertEqual(self.ai_calls, 0)

    async def test_empty_or_invalid_image_does_not_create_page(self):
        async def invalid():
            self.scanner.calls += 1
            return b"not-a-jpeg"
        self.scanner.scan_page = invalid
        job = await self.page(await self.draft())
        self.assertEqual(job["status"], "error")
        self.assertEqual(job["pages"], [])
        self.assertNotIn("not-a-jpeg", job["error"])

    async def test_ai_disabled_never_runs_ocr_or_ai(self):
        job = await self.page(await self.draft())
        self.state.settings["ai_enabled"] = False
        async def forbidden(jid):
            self.fail("OCR must not run when AI disabled")
        self.state.ocr = forbidden
        response = await self.post(f"/api/jobs/{job['id']}/suggest", {})
        self.assertEqual(response.status, 409)
        self.assertEqual(self.ai_calls, 0)

    async def test_archive_collision_never_overwrites(self):
        existing = self.state.archive / "existing.pdf"
        existing.write_bytes(b"untouched")
        job = await self.page(await self.draft())
        response = await self.post(f"/api/jobs/{job['id']}/save", {"filename": "EXISTING.pdf"})
        self.assertEqual(response.status, 409)
        self.assertEqual(existing.read_bytes(), b"untouched")
        self.assertEqual(self.state.job(job["id"])["status"], "ready")

    async def test_ai_failure_allows_manual_save(self):
        job = await self.page(await self.draft())
        async def ocr(jid):
            return "Synthetic letter"
        self.state.ocr = ocr
        self.ai_error = True
        response = await self.post(f"/api/jobs/{job['id']}/suggest", {})
        self.assertEqual(response.status, 502)
        self.assertNotIn("secret-should", await response.text())
        response = await self.post(f"/api/jobs/{job['id']}/save", {"filename": "Manual"})
        self.assertEqual(response.status, 200, await response.text())

    async def test_ai_suggestion_never_saves_or_changes_manual_name(self):
        job = await self.page(await self.draft())
        async def ocr(jid):
            return "Synthetic letter"
        self.state.ocr = ocr
        response = await self.post(f"/api/jobs/{job['id']}/suggest", {})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["filename"], "2026-12-03_Absender_Brief_Test.pdf")
        self.assertEqual(self.state.job(job["id"])["status"], "ready")
        self.assertEqual(list(self.state.archive.iterdir()), [])

    async def test_free_space_and_disabled_scanning(self):
        with patch.object(backend.shutil, "disk_usage", return_value=type("Usage", (), {"free": -1})()):
            response = await self.post("/api/jobs", {"request_id": rid()})
            self.assertEqual(response.status, 507)
        job = await self.draft()
        self.state.settings["scan_enabled"] = False
        response = await self.post(f"/api/jobs/{job['id']}/pages", {"request_id": rid()})
        self.assertEqual(response.status, 409)
        self.assertEqual(self.scanner.calls, 0)

    async def test_publication_crash_recovers_only_matching_job_metadata(self):
        job = await self.page(await self.draft())
        self.state.db.execute("UPDATE jobs SET filename='recovered.pdf' WHERE id=?", (job["id"],))
        self.state.db.commit()
        self.state.build_pdf(job["id"])
        await self.client.close()
        await self.open_client()
        self.assertEqual(self.state.job(job["id"])["status"], "saved")
        self.assertEqual(self.scanner.calls, 1)


class ScannerContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_pipeline_and_options_confirmed_before_single_post(self):
        posted = []
        options = [backend.JPG_PIPELINE]
        async def context(request):
            return web.json_response({"devices": [{"id": "synthetic", "features": {
                "--mode": {"options": ["Color"]}, "--source": {"options": ["Flatbed"]},
                "--resolution": {"options": [150, 200, 300]}}, "settings": {"pipeline": {"options": options}}}]})
        async def scan(request):
            posted.append(await request.json())
            return web.json_response({"file": {"name": "synthetic page.jpg"}})
        async def file(request):
            return web.Response(body=jpeg(), content_type="image/jpeg")
        app = web.Application()
        app.router.add_get("/api/v1/context", context)
        app.router.add_post("/api/v1/scan", scan)
        app.router.add_get("/api/v1/files/{name}", file)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        scanner = backend.Scanner({"scanner_url": str(server.make_url("/")), "scanner_device_id": "synthetic",
                                   "scan_mode": "Color", "scan_source": "Flatbed", "scan_resolution": 200})
        self.assertEqual(await scanner.scan_page(), jpeg())
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["pipeline"], backend.JPG_PIPELINE)
        self.assertEqual(posted[0]["params"]["resolution"], 200)
        self.assertEqual(posted[0]["batch"], "none")
        options.clear()
        with self.assertRaises(backend.Problem):
            await scanner.scan_page()
        self.assertEqual(len(posted), 1)


if __name__ == "__main__":
    unittest.main()
