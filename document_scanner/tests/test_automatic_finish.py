"""Synthetic complete-PDF, fallback, collision and shutdown guarantees."""
import asyncio
import io
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

from PIL import Image
from pypdf import PdfReader

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend


class AutomaticFinishTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        async def ai(text, settings):
            return {"date": "2026-12-05", "type": "Gewerbeummeldung", "sender": "Gemeinde", "subject": ""}
        stream = io.BytesIO()
        Image.new("RGB", (40, 60), "white").save(stream, "JPEG")
        class Scanner:
            async def scan_page(self):
                return stream.getvalue()
        self.state = backend.State({"data_dir": str(root / "data"), "archive_dir": str(root / "archive"),
                                    "min_free_mb": 0, "scan_enabled": True, "scan_resolution": 300,
                                    "ai_enabled": True}, lambda settings: Scanner(), ai)
        self.addCleanup(self.state.db.close)
        self.jid = self.state.create_draft(str(uuid.uuid4()))
        for _ in range(2):
            await self.state.begin_page(self.jid, str(uuid.uuid4()))
        self.state.ocr = AsyncMock(return_value="Gewerbeummeldung vom 05.12.2026")

    async def test_complete_two_page_pdf_has_short_ai_name(self):
        job = await self.state.finalize_panel_document(self.jid)
        self.assertEqual(job["status"], "saved")
        self.assertIn("Gewerbeummeldung", job["filename"])
        self.assertLessEqual(len(job["filename"]), 64)
        self.assertEqual(len(PdfReader(self.state.archive / job["filename"]).pages), 2)
        self.assertEqual([p["dpi"] for p in job["pages"]], [300, 300])
        self.assertFalse(self.state.saving)

    async def test_ai_failure_still_saves_pdf_and_never_exposes_failure_detail(self):
        self.state.ai = AsyncMock(side_effect=RuntimeError("private failure detail"))
        job = await self.state.finalize_panel_document(self.jid)
        self.assertEqual(job["status"], "saved")
        self.assertRegex(job["filename"], r"^Scan_\d{4}-\d{2}-\d{2}_\d{6}\.pdf$")
        self.assertNotIn("private failure detail", str(job))
        self.assertIn("KI-Name nicht verfügbar", job["error"])
        self.assertEqual(len(PdfReader(self.state.archive / job["filename"]).pages), 2)

    async def test_collision_uses_short_suffix_without_overwriting(self):
        proposed = backend.filename_from_metadata(await self.state.ai("text", {}))
        existing = self.state.archive / proposed
        existing.write_bytes(b"existing unrelated document")
        job = await self.state.finalize_panel_document(self.jid)
        self.assertEqual(existing.read_bytes(), b"existing unrelated document")
        self.assertTrue(job["filename"].endswith("_2.pdf"))
        self.assertLessEqual(len(job["filename"]), 64)

    async def test_ai_wait_does_not_hold_global_scanner_mutex(self):
        entered, release = asyncio.Event(), asyncio.Event()
        original = self.state.ai
        async def ai(text, settings):
            entered.set()
            await release.wait()
            return await original(text, settings)
        self.state.ai = ai
        task = asyncio.create_task(self.state.finalize_panel_document(self.jid))
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(self.state.mutex.acquire(), 1)
        self.state.mutex.release()
        self.assertIn(self.jid, self.state.saving)
        self.assertIsNone(self.state.active_scan)
        release.set()
        await task

    async def test_cancel_during_publication_waits_for_worker_and_keeps_saved_pdf(self):
        entered, release = threading.Event(), threading.Event()
        original = self.state.build_pdf
        def build(*args):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test release missing")
            return original(*args)
        self.state.build_pdf = build
        task = asyncio.create_task(self.state.finalize_panel_document(self.jid))
        self.addCleanup(release.set)
        self.assertTrue(await asyncio.to_thread(entered.wait, 1))
        task.cancel()
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertIn(self.jid, self.state.saving)
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        job = self.state.job(self.jid)
        self.assertEqual(job["status"], "saved")
        self.assertEqual(len(PdfReader(self.state.archive / job["filename"]).pages), 2)

    async def test_failed_page_is_not_silently_saved_as_complete(self):
        self.state.db.execute("UPDATE jobs SET status='error',error='failed page' WHERE id=?", (self.jid,))
        self.state.db.commit()
        self.state.ai = AsyncMock()
        with self.assertRaises(backend.Problem):
            await self.state.finalize_panel_document(self.jid)
        self.state.ai.assert_not_awaited()
        self.assertEqual(list(self.state.archive.iterdir()), [])

    async def test_owned_published_pdf_reconciles_without_another_ai_call(self):
        first = await self.state.finalize_panel_document(self.jid)
        self.state.db.execute("UPDATE jobs SET status='ready' WHERE id=?", (self.jid,))
        self.state.db.commit()
        self.state.ai = AsyncMock(side_effect=AssertionError("must not run"))
        second = await self.state.finalize_panel_document(self.jid)
        self.assertEqual(second["filename"], first["filename"])
        self.assertEqual(len(list(self.state.archive.iterdir())), 1)
        self.state.ai.assert_not_awaited()

    async def test_ocr_budget_includes_later_pages(self):
        del self.state.ocr
        pages = self.state.pages(self.jid)
        for index, page in enumerate(pages):
            self.state.page_path(self.jid, page["id"], ".txt").write_text("First page " * 4000 if index == 0 else "Important second page")
            self.state.page_path(self.jid, page["id"], ".pdf").write_bytes(b"cached OCR marker")
        text = await self.state.ocr(self.jid)
        self.assertIn("Important second page", text)
        self.assertLessEqual(len(text), 32000)


if __name__ == "__main__":
    unittest.main()
