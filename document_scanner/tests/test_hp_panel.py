"""Synthetic panel routing tests; no printer, network, cloud or user files."""
import asyncio
import io
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

from PIL import Image
from pypdf import PdfReader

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
        self.fail = False

    async def scan_page(self):
        self.calls += 1
        self.started.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError("Scan outcome unknown")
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
        self.now = 1000.0
        self.finalization_calls = []
        self.finalizer_gate = None

        async def finalize(job_id):
            self.finalization_calls.append(job_id)
            if self.finalizer_gate is not None:
                await self.finalizer_gate.wait()
            async with self.state.mutex:
                if self.state.job(job_id)["status"] == "saved":
                    return self.state.job(job_id)
                name = "Test_" + job_id[:8] + ".pdf"
                self.state.db.execute("UPDATE jobs SET filename=? WHERE id=?", (name, job_id))
                self.state.db.commit()
                self.state.saving.add(job_id)
                snapshot = [dict(p) for p in self.state.pages(job_id)]
            try:
                await asyncio.to_thread(self.state.build_pdf, job_id, name, snapshot)
                self.state.db.execute("UPDATE jobs SET status='saved' WHERE id=?", (job_id,))
                self.state.db.commit()
                return self.state.job(job_id)
            finally:
                self.state.saving.discard(job_id)

        self.state.finalize_panel_document = finalize
        self.lexware = FakeLexware()
        self.panel = HPPanel(self.state, "http://printer.invalid", self.lexware,
                             listener_factory=FakeListener, clock=lambda: self.now)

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

    def session(self, job_id):
        return dict(self.state.db.execute("SELECT * FROM panel_document_sessions WHERE job_id=?", (job_id,)).fetchone())

    async def until(self, condition):
        for _ in range(1000):
            if condition():
                return
            await asyncio.sleep(0.001)
        self.fail("Background condition did not complete")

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

    async def test_repeated_documents_button_appends_and_idle_publishes_one_pdf(self):
        first, second = rid(), rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        await self.panel.callback(second, "documents")
        await self.drain()
        self.assertEqual(self.event(first)["job_id"], self.event(second)["job_id"])
        self.assertEqual(self.scanner.calls, 2)
        job_id = self.event(first)["job_id"]
        self.now += 60
        await self.panel._close_due()
        await self.drain()
        self.assertEqual(self.finalization_calls, [job_id])
        job = self.state.job(job_id)
        self.assertEqual(job["status"], "saved")
        self.assertEqual(len(PdfReader(self.state.archive / job["filename"]).pages), 2)
        await self.panel._close_due()
        await self.panel.callback(first, "documents")
        await self.drain()
        self.assertEqual((self.scanner.calls, len(self.finalization_calls)), (2, 1))

    async def test_timer_is_paused_during_following_scan_and_resets_after_completion(self):
        first, second = rid(), rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        job_id = self.event(first)["job_id"]
        self.now += 59
        self.scanner.started.clear()
        self.scanner.gate = asyncio.Event()
        await self.panel.callback(second, "documents")
        await self.scanner.started.wait()
        self.now += 100
        await self.panel._close_due()
        self.assertEqual(self.finalization_calls, [])
        self.assertEqual(self.session(job_id)["phase"], "scanning")
        self.scanner.gate.set()
        await self.drain()
        self.assertEqual(self.session(job_id)["deadline"], self.now + 60)
        self.now += 59
        await self.panel._close_due()
        self.assertEqual(self.finalization_calls, [])
        self.now += 1
        await self.panel._close_due()
        await self.drain()
        self.assertEqual(self.finalization_calls, [job_id])

    async def test_lexware_closes_batch_without_waiting_for_naming_and_next_documents_is_new(self):
        first, lex, second = rid(), rid(), rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        job_id = self.event(first)["job_id"]
        self.finalizer_gate = asyncio.Event()
        await self.panel.callback(lex, "lexware")
        await self.until(lambda: self.event(lex)["status"] == "uploaded")
        self.assertEqual(self.lexware.posts, 1)
        self.assertEqual(self.finalization_calls, [job_id])
        self.assertEqual(self.session(job_id)["phase"], "finalizing")
        self.assertFalse(self.finalizer_gate.is_set())
        await self.panel.callback(second, "documents")
        await self.until(lambda: self.event(second)["status"] == "ready")
        self.assertNotEqual(self.event(second)["job_id"], job_id)
        self.finalizer_gate.set()
        await self.drain()
        self.assertEqual(self.session(job_id)["phase"], "saved")
        self.assertEqual(self.scanner.calls, 2)

    async def test_new_document_event_at_deadline_closes_old_batch_before_new_page(self):
        first, second = rid(), rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        job_id = self.event(first)["job_id"]
        self.now += 60
        await self.panel.callback(second, "documents")
        await self.drain()
        self.assertNotEqual(self.event(second)["job_id"], job_id)
        self.assertEqual(self.finalization_calls, [job_id])
        self.assertEqual(len(self.state.job(job_id)["pages"]), 1)

    async def test_failed_following_page_keeps_existing_pages_for_review(self):
        first, second, third = rid(), rid(), rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        job_id = self.event(first)["job_id"]
        self.scanner.fail = True
        await self.panel.callback(second, "documents")
        await self.drain()
        self.assertEqual(self.session(job_id)["phase"], "needs_review")
        self.now += 600
        await self.panel._close_due()
        self.assertEqual(self.finalization_calls, [])
        self.assertEqual(len(self.state.job(job_id)["pages"]), 1)
        self.scanner.fail = False
        await self.panel.callback(third, "documents")
        await self.drain()
        self.assertNotEqual(self.event(third)["job_id"], job_id)

    async def test_preflight_rejection_preserves_existing_batch_deadline(self):
        first, second = rid(), rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        job_id = self.event(first)["job_id"]
        deadline = self.session(job_id)["deadline"]
        self.lexware.busy = True
        await self.panel.callback(second, "documents")
        await self.drain()
        self.assertEqual(self.event(second)["status"], "rejected")
        self.assertEqual(self.session(job_id)["phase"], "collecting")
        self.assertEqual(self.session(job_id)["deadline"], deadline)
        self.assertEqual(self.scanner.calls, 1)

    async def test_manual_edit_detaches_and_manual_save_is_not_republished(self):
        first = rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        job_id = self.event(first)["job_id"]
        async with self.state.mutex:
            self.panel.release_for_ui(job_id)
        self.assertEqual(self.session(job_id)["phase"], "needs_review")
        self.now += 600
        await self.panel._close_due()
        self.assertEqual(self.finalization_calls, [])
        self.state.db.execute("UPDATE jobs SET status='saved' WHERE id=?", (job_id,))
        self.state.db.commit()
        self.assertIsNone(self.panel.health()["document_session"])
        await self.panel._close_due()
        self.assertEqual(self.session(job_id)["phase"], "saved")
        self.assertEqual(self.finalization_calls, [])

    async def test_restart_finalizes_expired_completed_pages_without_rescan(self):
        first = rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        job_id = self.event(first)["job_id"]
        await self.panel.stop()
        self.now += 60
        self.panel = HPPanel(self.state, "http://printer.invalid", self.lexware,
                             listener_factory=FakeListener, clock=lambda: self.now)
        await self.panel.start()
        await self.panel._close_due()
        await self.drain()
        self.assertEqual(self.session(job_id)["phase"], "saved")
        self.assertEqual((self.scanner.calls, self.lexware.posts), (1, 0))

    async def test_background_timer_runs_when_clock_deadline_arrives(self):
        await self.panel.start()
        request_id = rid()
        await self.panel.callback(request_id, "documents")
        await self.drain()
        job_id = self.event(request_id)["job_id"]
        self.now += 60
        self.panel._wake.set()
        await self.until(lambda: self.session(job_id)["phase"] == "saved")
        self.assertEqual(self.finalization_calls, [job_id])
        self.assertEqual(self.scanner.calls, 1)

    async def test_failed_publication_stays_for_review_without_automatic_retry(self):
        request_id = rid()
        await self.panel.callback(request_id, "documents")
        await self.drain()
        job_id = self.event(request_id)["job_id"]
        calls = []

        async def fail(jid):
            calls.append(jid)
            raise RuntimeError("credential-must-not-leak")

        self.state.finalize_panel_document = fail
        self.now += 60
        await self.panel._close_due()
        await self.drain()
        self.assertEqual(self.session(job_id)["phase"], "needs_review")
        self.assertNotIn("credential", str(self.panel.health()))
        self.now += 600
        await self.panel._close_due()
        await self.drain()
        self.assertEqual(calls, [job_id])
        self.assertEqual(len(self.state.job(job_id)["pages"]), 1)

    async def test_cancelled_finalization_is_recovered_without_scan_or_duplicate_pdf(self):
        first = rid()
        await self.panel.callback(first, "documents")
        await self.drain()
        job_id = self.event(first)["job_id"]
        self.finalizer_gate = asyncio.Event()
        self.now += 60
        await self.panel._close_due()
        await self.until(lambda: self.finalization_calls == [job_id])
        await self.panel.stop()
        self.assertEqual(self.session(job_id)["phase"], "finalizing")
        self.finalizer_gate = None
        self.panel = HPPanel(self.state, "http://printer.invalid", self.lexware,
                             listener_factory=FakeListener, clock=lambda: self.now)
        await self.panel.start()
        await self.panel._close_due()
        await self.drain()
        self.assertEqual(self.session(job_id)["phase"], "saved")
        self.assertEqual(len(list(self.state.archive.glob("*.pdf"))), 1)
        self.assertEqual((self.scanner.calls, self.lexware.posts), (1, 0))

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
