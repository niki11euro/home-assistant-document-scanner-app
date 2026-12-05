"""Synthetic panel routing tests; no printer, network, cloud or user files."""
import asyncio
import io
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend
from hp_panel import HPPanel
from lexware_bridge_client import BridgeError


def rid():
    return str(uuid.uuid4())


class FakeListener:
    def __init__(self, url, destinations, callback, *, state_path):
        self.started = False
        self.destinations = destinations

    async def start(self):
        self.started = True

    async def stop(self):
        self.started = False

    def health(self):
        return {"ready": self.started}


class FakeScanner:
    def __init__(self):
        self.calls = 0
        self.started = asyncio.Event()
        self.gate = None

    async def scan_page(self):
        self.calls += 1
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        stream = io.BytesIO()
        Image.new("RGB", (40, 60), "white").save(stream, "JPEG")
        return stream.getvalue()


class FakeLexware:
    def __init__(self):
        self.posts = 0
        self.waits = 0
        self.busy = False
        self.enabled = True
        self.launch_error = None
        self.status_error = False
        self.final_phase = "uploaded"
        self.job_id = rid()

    async def status(self):
        if self.status_error:
            raise RuntimeError("credential-must-not-leak")
        return {"busy": self.busy, "jobs": [], "scan_enabled": self.enabled,
                "upload_enabled": self.enabled, "scanner_configured": True, "upload_configured": True}

    async def launch_scan(self, request_id):
        self.posts += 1
        if self.launch_error:
            raise self.launch_error
        return {"id": self.job_id, "scan_request_id": request_id, "status": "scanning"}

    async def wait_job(self, request_id, timeout):
        self.waits += 1
        return {"id": self.job_id, "scan_request_id": request_id, "status": self.final_phase}


class PanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.scanner = FakeScanner()
        self.ai_calls = 0

        async def ai(*args):
            self.ai_calls += 1
            raise AssertionError("Panel must not invoke cloud naming")

        self.settings = {"data_dir": str(root / "data"), "archive_dir": str(root / "archive"),
                         "min_free_mb": 0, "scan_enabled": True, "scan_resolution": 300}
        self.state = backend.State(self.settings, lambda settings: self.scanner, ai)
        self.lexware = FakeLexware()
        self.panel = HPPanel(self.state, "http://printer.invalid", self.lexware, listener_factory=FakeListener)

    async def asyncTearDown(self):
        await self.panel.stop()
        tasks = list(self.state.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.state.db.close()
        self.tmp.cleanup()

    async def drain(self):
        while self.panel._tasks:
            await asyncio.gather(*list(self.panel._tasks))

    def event(self, request_id):
        return next(e for e in self.panel.health()["recent_events"] if e["request_id"] == request_id)

    async def test_startup_has_no_scan_upload_or_cloud_side_effects(self):
        await self.panel.start()
        self.assertTrue(self.panel.health()["listener"]["ready"])
        self.assertEqual((self.scanner.calls, self.lexware.posts, self.ai_calls), (0, 0, 0))
        self.assertEqual(self.state.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)

    async def test_documents_creates_one_300dpi_draft_without_save_or_ai_and_deduplicates(self):
        request_id = rid()
        await self.panel.callback(request_id, "documents")
        self.assertIsNotNone(self.state.active_scan)
        await self.drain()
        await self.panel.callback(request_id, "documents")
        await self.drain()
        event = self.event(request_id)
        self.assertEqual(event["status"], "ready")
        job = self.state.job(event["job_id"])
        self.assertEqual(job["status"], "ready")
        self.assertEqual([page["dpi"] for page in job["pages"]], [300])
        self.assertIsNone(job["filename"])
        self.assertEqual((self.scanner.calls, self.lexware.posts, self.ai_calls), (1, 0, 0))
        self.assertEqual(list(self.state.archive.iterdir()), [])
        self.assertIsNone(self.state.active_scan)

    async def test_each_new_documents_button_event_creates_separate_draft(self):
        first, second = rid(), rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        await self.panel.callback(second, "documents")
        await self.drain()
        self.assertNotEqual(self.event(first)["job_id"], self.event(second)["job_id"])
        self.assertEqual(self.scanner.calls, 2)

    async def test_busy_event_is_rejected_not_queued(self):
        self.scanner.gate = asyncio.Event()
        first, second = rid(), rid()
        await self.panel.callback(first, "documents")
        await asyncio.wait_for(self.scanner.started.wait(), 1)
        await self.panel.callback(second, "lexware")
        self.assertEqual(self.event(second)["status"], "rejected")
        self.scanner.gate.set()
        await self.drain()
        self.assertEqual((self.scanner.calls, self.lexware.posts), (1, 0))
        await self.panel.callback(second, "lexware")
        await self.drain()
        self.assertEqual(self.lexware.posts, 0)

    async def test_external_lexware_busy_prevents_document_scan(self):
        self.lexware.busy = True
        request_id = rid()
        await self.panel.callback(request_id, "documents")
        await self.drain()
        self.assertEqual(self.event(request_id)["status"], "rejected")
        self.assertEqual(self.scanner.calls, 0)
        self.assertIsNone(self.state.active_scan)

    async def test_lexware_routes_only_once_and_records_upload(self):
        request_id = rid()
        await self.panel.callback(request_id, "lexware")
        await self.drain()
        await self.panel.callback(request_id, "lexware")
        await self.drain()
        self.assertEqual(self.event(request_id)["status"], "uploaded")
        self.assertEqual((self.lexware.posts, self.lexware.waits, self.scanner.calls), (1, 1, 0))

    async def test_uncertain_lexware_launch_is_only_reconciled_never_reposted(self):
        self.lexware.launch_error = BridgeError("unknown", "Ergebnis unklar.", outcome_unknown=True)
        request_id = rid()
        await self.panel.callback(request_id, "lexware")
        await self.drain()
        self.assertEqual(self.event(request_id)["status"], "uploaded")
        self.assertEqual((self.lexware.posts, self.lexware.waits), (1, 1))

    async def test_uncertain_upload_requires_review_without_reupload(self):
        self.lexware.final_phase = "needs_review"
        request_id = rid()
        await self.panel.callback(request_id, "lexware")
        await self.drain()
        self.assertEqual(self.event(request_id)["status"], "needs_review")
        self.assertEqual(self.lexware.posts, 1)

    async def test_preflight_failure_and_disabled_upload_have_no_physical_side_effect(self):
        self.lexware.status_error = True
        request_id = rid()
        await self.panel.callback(request_id, "documents")
        await self.drain()
        self.assertEqual(self.event(request_id)["status"], "rejected")
        self.assertNotIn("credential", str(self.panel.health()))
        self.lexware.status_error = False
        self.lexware.enabled = False
        other = rid()
        await self.panel.callback(other, "lexware")
        await self.drain()
        self.assertEqual(self.event(other)["status"], "rejected")
        self.assertEqual((self.scanner.calls, self.lexware.posts), (0, 0))

    async def test_restart_marks_accepted_work_interrupted_and_never_resumes(self):
        request_id = rid()
        self.state.db.execute("INSERT INTO panel_events VALUES(?,?,'accepted',NULL,NULL,0)",
                              (request_id, "lexware"))
        self.state.db.commit()
        self.panel = HPPanel(self.state, "http://printer.invalid", self.lexware, listener_factory=FakeListener)
        await self.panel.start()
        await self.panel.callback(request_id, "lexware")
        await self.drain()
        self.assertEqual(self.event(request_id)["status"], "interrupted")
        self.assertEqual((self.scanner.calls, self.lexware.posts), (0, 0))

    async def test_stop_cancels_active_document_work_and_keeps_interrupted_journal(self):
        self.scanner.gate = asyncio.Event()
        request_id = rid()
        await self.panel.callback(request_id, "documents")
        await asyncio.wait_for(self.scanner.started.wait(), 1)
        await self.panel.stop()
        self.assertEqual(self.event(request_id)["status"], "interrupted")
        self.assertIsNone(self.state.active_scan)
        self.assertEqual(self.scanner.calls, 1)


if __name__ == "__main__":
    unittest.main()
