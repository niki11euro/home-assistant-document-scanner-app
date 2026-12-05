"""Loopback-only bridge tests: never access a scanner or Lexware service."""
import asyncio
import sys
import unittest
import uuid
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lexware_bridge_client import BridgeError, LexwareBridgeClient


TOKEN = "synthetic-local-token-" + "x" * 32


class LexwareBridgeClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.request_id = str(uuid.uuid4())
        self.job = {"id": str(uuid.uuid4()), "scan_request_id": self.request_id, "status": "queued"}
        self.posts = 0
        self.gets = 0
        self.scenario = "normal"

        async def status(request):
            self.assertEqual(request.headers.get("Authorization"), "Bearer " + TOKEN)
            self.gets += 1
            if self.scenario == "bad_status":
                return web.json_response({"busy": "no", "jobs": []})
            if self.scenario == "wait" and self.gets >= 2:
                self.job["status"] = "uploaded"
            busy = self.job["status"] not in {"uploaded", "error", "needs_review"}
            return web.json_response({"busy": busy, "active_job_id": self.job["id"] if busy else None,
                                      "jobs": [self.job]})

        async def scan(request):
            self.posts += 1
            self.assertEqual(request.headers.get("Authorization"), "Bearer " + TOKEN)
            self.assertEqual(request.headers.get("X-Scan-Request-ID"), self.request_id)
            self.assertEqual(await request.json(), {})
            if self.scenario == "timeout":
                await asyncio.sleep(.2)
            if self.scenario == "uncertain":
                return web.json_response({"error": TOKEN}, status=500)
            if self.scenario == "used":
                return web.json_response({"code": "scan_request_already_used", "error": TOKEN}, status=409)
            if self.scenario == "redirect":
                raise web.HTTPFound("/other")
            if self.scenario == "oversize":
                return web.Response(body=b"{" + b" " * (1024 * 1024 + 1) + b"}")
            return web.json_response({"job": self.job}, status=202)

        app = web.Application()
        app.router.add_get("/api/status", status)
        app.router.add_post("/api/scan", scan)
        app.router.add_post("/other", scan)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.client = LexwareBridgeClient(str(self.server.make_url("/")), TOKEN,
                                          request_timeout=.08, poll_interval=.005)

    async def test_exact_single_post_then_safe_status_polls(self):
        self.scenario = "wait"
        self.assertEqual((await self.client.launch_scan(self.request_id))["id"], self.job["id"])
        self.assertEqual((await self.client.wait_job(self.request_id, timeout=1))["status"], "uploaded")
        self.assertEqual(self.posts, 1)
        self.assertGreaterEqual(self.gets, 2)

    async def test_ambiguous_failures_never_retry_post_or_leak_body(self):
        for scenario in ("timeout", "uncertain", "used", "redirect", "oversize"):
            with self.subTest(scenario=scenario):
                self.scenario = scenario
                before = self.posts
                with self.assertRaises(BridgeError) as raised:
                    await self.client.launch_scan(self.request_id)
                self.assertTrue(raised.exception.outcome_unknown)
                self.assertNotIn(TOKEN, str(raised.exception))
                self.assertEqual(self.posts, before + 1)

    async def test_invalid_identity_does_not_send(self):
        with self.assertRaises(BridgeError):
            await self.client.launch_scan("not-a-uuid")
        self.assertEqual(self.posts, 0)
        for token in ("", "short", "ä" * 40, "x" * 35 + "\n"):
            with self.assertRaises(BridgeError):
                LexwareBridgeClient(str(self.server.make_url("/")), token)

    async def test_malformed_status_and_wait_timeout_fail_without_post(self):
        self.scenario = "bad_status"
        with self.assertRaises(BridgeError) as raised:
            await self.client.status()
        self.assertEqual(raised.exception.code, "invalid_status")
        self.scenario = "normal"
        with self.assertRaises(BridgeError) as raised:
            await self.client.wait_job(str(uuid.uuid4()), timeout=.02)
        self.assertEqual(raised.exception.code, "job_timeout")
        self.assertTrue(raised.exception.outcome_unknown)
        self.assertEqual(self.posts, 0)

    async def test_terminal_uncertain_upload_is_returned_without_retry(self):
        self.job["status"] = "needs_review"
        result = await self.client.wait_job(self.request_id, timeout=1)
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(self.posts, 0)


if __name__ == "__main__":
    unittest.main()
