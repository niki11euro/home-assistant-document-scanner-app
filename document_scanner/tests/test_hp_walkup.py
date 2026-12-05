"""Synthetic HP device; no printer, scanner or cloud request is used."""
import asyncio
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
import xml.etree.ElementTree as ET

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hp_walkup import (WalkupListener, WalkupError, DESTINATIONS, EVENTS,
                       WALKUP_NS, HOST_NS, DD_NS, EVENT_NS, _xml)


def text(node, name):
    item = next((item for item in node if item.tag.split("}")[-1] == name), None)
    return item.text if item is not None else ""


class PrinterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "state.json"
        self.destinations = {}
        self.posts = 0
        self.deletes = []
        self.events = []
        self.version = 1
        self.calls = []
        self.delivered = []
        self.fail_callback = False
        self.response_failure = False
        self.drop_post_response = False
        self.changed_event_on_post = None
        self.selection_confirmed = True
        self.ignore_delete = False
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.base = str(self.server.make_url("")).rstrip("/")
        self.listener = self.new_listener()
        self.addAsyncCleanup(self.listener.stop)

    def new_listener(self):
        return WalkupListener(self.base, {"documents": "HA Dokumente", "lexware": "HA Lexware"},
                              self.callback, state_path=self.path, poll_seconds=1)

    async def callback(self, request_id, key):
        self.delivered.append((request_id, key))
        if self.fail_callback:
            raise RuntimeError("credential-must-not-leak")

    def emit(self, stamp, uri, category="ScanEvent"):
        self.events.append((category, stamp, uri))
        self.version += 1

    async def handle(self, request):
        self.calls.append((request.method, request.path))
        if request.path == EVENTS:
            if self.response_failure:
                return web.Response(status=503)
            etag = '"' + str(self.version) + '"'
            if request.headers.get("If-None-Match") == etag:
                return web.Response(status=304)
            root = ET.Element(f"{{{EVENT_NS}}}EventTable")
            for category, stamp, uri in self.events:
                node = ET.SubElement(root, f"{{{EVENT_NS}}}Event")
                ET.SubElement(node, f"{{{DD_NS}}}UnqualifiedEventCategory").text = category
                ET.SubElement(node, f"{{{DD_NS}}}AgingStamp").text = stamp
                payload = ET.SubElement(node, f"{{{EVENT_NS}}}Payload")
                ET.SubElement(payload, f"{{{DD_NS}}}ResourceURI").text = uri
            return web.Response(body=ET.tostring(root), headers={"ETag": etag})
        if request.path == DESTINATIONS:
            if request.method == "GET":
                root = ET.Element(f"{{{WALKUP_NS}}}WalkupScanDestinations")
                for path, (name, hostname) in self.destinations.items():
                    node = ET.SubElement(root, f"{{{WALKUP_NS}}}WalkupScanDestination")
                    ET.SubElement(node, f"{{{DD_NS}}}ResourceURI").text = self.base + path
                    ET.SubElement(node, f"{{{DD_NS}}}Name").text = name
                    ET.SubElement(node, f"{{{HOST_NS}}}Hostname").text = hostname
                return web.Response(body=ET.tostring(root))
            if request.method == "POST":
                self.posts += 1
                root = _xml(await request.read())
                assert root.tag == f"{{{WALKUP_NS}}}WalkupScanDestination"
                path = DESTINATIONS + "/" + str(uuid.uuid4())
                self.destinations[path] = (text(root, "Name"), text(root, "Hostname"))
                if self.changed_event_on_post is not None:
                    self.emit(self.changed_event_on_post, self.base + path)
                if self.drop_post_response:
                    request.transport.close()
                    return web.Response(status=500)
                return web.Response(status=201, headers={"Location": self.base + path})
        if request.method == "GET" and request.path in self.destinations:
            name, hostname = self.destinations[request.path]
            node = ET.Element(f"{{{WALKUP_NS}}}WalkupScanDestination")
            ET.SubElement(node, f"{{{DD_NS}}}ResourceURI").text = self.base + request.path
            ET.SubElement(node, f"{{{DD_NS}}}Name").text = name
            ET.SubElement(node, f"{{{HOST_NS}}}Hostname").text = hostname
            if self.selection_confirmed:
                settings = ET.SubElement(node, f"{{{WALKUP_NS}}}WalkupScanSettings")
                ET.SubElement(settings, f"{{{WALKUP_NS}}}Shortcut").text = "SavePDF"
            return web.Response(body=ET.tostring(node))
        if request.method == "DELETE" and request.path in self.destinations:
            self.deletes.append(request.path)
            if not self.ignore_delete:
                del self.destinations[request.path]
            return web.Response(status=204)
        return web.Response(status=404)

    async def connect_without_task(self):
        self.listener._save_state()
        self.listener._session = aiohttp.ClientSession()
        await self.listener._events(baseline=True)
        await self.listener._ensure_destinations()
        await self.listener._events(baseline=True)

    async def wait_ready(self, listener=None):
        listener = listener or self.listener
        async with asyncio.timeout(3):
            while not listener.health()["ready"]:
                await asyncio.sleep(0.01)

    async def test_real_loop_registers_two_targets_without_scanning_and_routes_each_once(self):
        await self.listener.start()
        await self.wait_ready()
        self.assertEqual(self.posts, 2)
        self.assertEqual([x["name"] for x in self.listener.health()["destinations"]],
                         ["HA Dokumente", "HA Lexware"])
        for key, path in self.listener._owned.items():
            self.emit("9-" + str(len(self.events) + 1), self.base + path)
        async with asyncio.timeout(3):
            while len(self.delivered) < 2:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        self.assertEqual([x[1] for x in self.delivered], ["documents", "lexware"])
        self.assertNotEqual(self.delivered[0][0], self.delivered[1][0])
        self.assertTrue(all(path in (DESTINATIONS, EVENTS)
                            or (method == "GET" and path in self.listener._owned.values())
                            for method, path in self.calls))

    async def test_visible_hostnames_are_short_distinct_and_ownership_names_are_scoped(self):
        await self.connect_without_task()
        entries = [self.destinations[self.listener._owned[key]] for key in ("documents", "lexware")]
        self.assertEqual([hostname for _, hostname in entries], ["Dokumente", "Lexware"])
        for key, (name, hostname) in zip(("documents", "lexware"), entries):
            self.assertTrue(name.endswith("[" + self.listener._owner.hex[:16] + "]"))
            self.assertLessEqual(len(name), 31)
            self.assertTrue(name.isascii())
            self.assertNotIn(self.listener._owner.hex[:16], hostname)
        other = WalkupListener(self.base, self.listener.destinations, self.callback,
                               state_path=Path(self.temp.name) / "other.json")
        self.assertEqual(other._hostname("documents"), "Dokumente")
        self.assertNotEqual(other._registration_name("documents"), self.listener._registration_name("documents"))
        # Status labels stay readable and never expose the internal owner tag.
        self.assertEqual([entry["name"] for entry in self.listener.health()["destinations"]],
                         ["HA Dokumente", "HA Lexware"])

    async def test_long_friendly_name_keeps_owner_marker_within_hp_limit(self):
        listener = WalkupListener(self.base, {"documents": "D" * 32}, self.callback,
                                  state_path=Path(self.temp.name) / "long-name.json")
        name = listener._registration_name("documents")
        self.assertEqual(len(name), 31)
        self.assertTrue(name.endswith("[" + listener._owner.hex[:16] + "]"))

    async def test_printer_hostname_case_normalization_keeps_existing_targets(self):
        await self.connect_without_task()
        original = dict(self.listener._owned)
        self.destinations = {path: (name, hostname.upper())
                             for path, (name, hostname) in self.destinations.items()}
        await self.listener._ensure_destinations()
        self.assertEqual(self.listener._owned, original)
        self.assertEqual(self.posts, 2)
        self.assertEqual(self.deletes, [])

    async def test_matching_visible_computer_names_do_not_adopt_or_delete_foreign_targets(self):
        foreign_paths = [DESTINATIONS + "/" + str(uuid.uuid4()) for _ in range(2)]
        other = WalkupListener(self.base, self.listener.destinations, self.callback,
                               state_path=Path(self.temp.name) / "another-owner.json")
        self.destinations[foreign_paths[0]] = ("HA Dokumente", "Dokumente")
        self.destinations[foreign_paths[1]] = (other._registration_name("documents"), "Dokumente")
        await self.connect_without_task()
        self.assertNotIn(self.listener._owned["documents"], foreign_paths)
        self.assertEqual(self.posts, 2)
        self.assertEqual(self.deletes, [])
        owned = set(self.listener._owned.values())
        await self.listener.stop()
        self.assertEqual(set(self.deletes), owned)
        self.assertTrue(all(path in self.destinations for path in foreign_paths))

    async def test_legacy_migration_removes_only_exactly_recorded_owned_resources(self):
        legacy = {}
        for key, name in self.listener.destinations.items():
            path = DESTINATIONS + "/" + str(uuid.uuid4())
            legacy[key] = path
            self.destinations[path] = (name, f"ha-scan-{self.listener._owner.hex[:16]}-{key}")
        self.listener._owned.update(legacy)
        self.listener._save_state()
        # Even the same old owner text at another URI is not enough to claim it.
        foreign = DESTINATIONS + "/" + str(uuid.uuid4())
        self.destinations[foreign] = (self.listener.destinations["documents"],
            f"ha-scan-{self.listener._owner.hex[:16]}-documents")
        await self.connect_without_task()
        self.assertEqual(set(self.deletes), set(legacy.values()))
        self.assertIn(foreign, self.destinations)
        self.assertEqual(self.posts, 2)
        self.assertTrue(all(self.listener._owned[key] != path for key, path in legacy.items()))
        self.assertEqual([self.destinations[self.listener._owned[key]][1]
                          for key in ("documents", "lexware")], ["Dokumente", "Lexware"])
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["destinations"], self.listener._owned)

    async def test_changed_legacy_ownership_at_cached_uri_is_not_deleted(self):
        for mismatch in ("name", "hostname"):
            with self.subTest(mismatch=mismatch):
                path = DESTINATIONS + "/" + str(uuid.uuid4())
                self.listener._owned["documents"] = path
                name = "HA Dokumente" if mismatch != "name" else "Foreign computer"
                hostname = (f"ha-scan-{self.listener._owner.hex[:16]}-documents"
                            if mismatch != "hostname" else "somebody-else")
                self.destinations[path] = (name, hostname)
                if self.listener._session is None:
                    self.listener._session = aiohttp.ClientSession()
                await self.listener._ensure_destinations()
                self.assertIn(path, self.destinations)
                self.assertNotIn(path, self.deletes)
                self.assertNotEqual(self.listener._owned["documents"], path)

    async def test_unconfirmed_legacy_deletion_never_registers_a_second_target(self):
        path = DESTINATIONS + "/" + str(uuid.uuid4())
        self.listener._owned["documents"] = path
        self.destinations[path] = ("HA Dokumente", f"ha-scan-{self.listener._owner.hex[:16]}-documents")
        self.ignore_delete = True
        self.listener._session = aiohttp.ClientSession()
        with self.assertRaisesRegex(WalkupError, "legacy_destination_removal_unconfirmed"):
            await self.listener._ensure_destinations()
        self.assertEqual(self.posts, 0)
        self.assertEqual(self.listener._owned["documents"], path)
        self.assertEqual(self.deletes, [path])

    async def test_startup_and_registration_window_events_are_not_replayed(self):
        stale = DESTINATIONS + "/" + str(uuid.uuid4())
        self.emit("1-1", self.base + stale)
        self.changed_event_on_post = "1-2"
        await self.listener.start()
        await self.wait_ready()
        await asyncio.sleep(0.3)
        self.assertEqual(self.delivered, [])

    async def test_duplicate_events_normalize_absolute_and_relative_uris(self):
        await self.connect_without_task()
        path = self.listener._owned["documents"]
        self.emit("2-1", self.base + path)
        self.emit("2-1", path)
        await self.listener._dispatch(await self.listener._events())
        await self.listener._dispatch(await self.listener._events())
        self.assertEqual(len(self.delivered), 1)

    async def test_unknown_or_forged_target_never_routes_or_makes_extra_requests(self):
        await self.connect_without_task()
        path = self.listener._owned["lexware"]
        self.emit("2-1", "https://evil.example" + path)
        self.emit("2-2", path + "/extra")
        self.emit("2-3", path + "?secret=1")
        self.emit("2-4", DESTINATIONS + "/" + str(uuid.uuid4()))
        self.emit("2-5", self.base + path, category="JobEvent")
        await self.listener._dispatch(await self.listener._events())
        self.assertEqual(self.delivered, [])

    async def test_callback_failure_is_consumed_and_private_error_is_hidden(self):
        await self.connect_without_task()
        self.fail_callback = True
        path = self.listener._owned["lexware"]
        self.emit("3-1", path)
        await self.listener._dispatch(await self.listener._events())
        self.version += 1  # Same event in a later response must not re-upload.
        await self.listener._dispatch(await self.listener._events())
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(self.listener.health()["error"], "scan_handler_failed")
        self.assertNotIn("credential", json.dumps(self.listener.health()))

    async def test_canceled_or_incomplete_panel_selection_does_not_start_scan(self):
        await self.connect_without_task()
        self.selection_confirmed = False
        self.emit("3-1", self.listener._owned["lexware"])
        await self.listener._dispatch(await self.listener._events())
        self.assertEqual(self.delivered, [])
        self.assertEqual(self.listener.health()["last_event"]["state"], "failed")

    async def test_new_boot_rebaselines_old_events_and_allows_reused_aging_stamp(self):
        await self.listener.start()
        await self.wait_ready()
        path = self.listener._owned["documents"]
        self.emit("9-1", path)
        async with asyncio.timeout(3):
            while len(self.delivered) < 1:
                await asyncio.sleep(0.01)
        epoch = self.listener._epoch
        self.events.clear()  # A restarted printer has a fresh event table.
        self.emit("8-1", "", category="PowerUpEvent")
        async with asyncio.timeout(3):
            while self.listener._epoch == epoch or not self.listener.health()["ready"]:
                await asyncio.sleep(0.01)
        self.emit("9-1", path)
        async with asyncio.timeout(3):
            while len(self.delivered) < 2:
                await asyncio.sleep(0.01)
        self.assertNotEqual(self.delivered[0][0], self.delivered[1][0])

    async def test_restart_reuses_owned_targets_without_claiming_same_named_foreign_target(self):
        foreign = DESTINATIONS + "/" + str(uuid.uuid4())
        self.destinations[foreign] = ("HA Dokumente", "somebody-else")
        await self.listener.start()
        await self.wait_ready()
        before = dict(self.listener._owned)
        self.assertNotIn(foreign, before.values())
        await self.listener.stop(unregister=False)
        restarted = self.new_listener()
        self.addAsyncCleanup(restarted.stop)
        await restarted.start()
        await self.wait_ready(restarted)
        self.assertEqual(restarted._owned, before)
        self.assertEqual(self.posts, 2)
        await restarted.stop()
        self.assertEqual(set(self.deletes), set(before.values()))
        self.assertIn(foreign, self.destinations)

    async def test_printer_loses_destinations_recreates_only_owned_targets(self):
        await self.connect_without_task()
        old = dict(self.listener._owned)
        self.destinations.clear()
        await self.listener._ensure_destinations()
        self.assertEqual(self.posts, 4)
        self.assertEqual(set(self.listener._owned), set(old))
        self.assertTrue(all(self.listener._owned[k] != old[k] for k in old))

    async def test_unknown_post_result_is_reconciled_without_duplicate_registration(self):
        await self.connect_without_task()
        self.destinations.pop(self.listener._owned["documents"])
        self.drop_post_response = True
        with self.assertRaises(aiohttp.ClientError):
            await self.listener._ensure_destinations()
        self.drop_post_response = False
        await self.listener._ensure_destinations()
        self.assertEqual(self.posts, 3)
        self.assertEqual(len(self.destinations), 2)

    async def test_disabled_listener_makes_no_requests(self):
        await self.listener.stop()
        disabled = WalkupListener(self.base, {"documents": "HA Dokumente"}, self.callback,
                                   state_path=self.path, enabled=False)
        await disabled.start()
        self.assertEqual(self.calls, [])
        self.assertEqual(disabled.health()["phase"], "disabled")

    def test_xml_and_uri_limits(self):
        for payload in (b'<!DOCTYPE x [<!ENTITY z "evil">]><x/>', b"<broken", b"x" * (128*1024+1)):
            with self.assertRaises(WalkupError):
                _xml(payload)
        for uri in ("http://user:password@localhost" + DESTINATIONS + "/" + str(uuid.uuid4()),
                    "//evil.example/" + str(uuid.uuid4()), "/DevMgmt/Security.xml",
                    DESTINATIONS + "/../../Scan/Jobs"):
            with self.assertRaises(WalkupError):
                self.listener._path(uri)


if __name__ == "__main__":
    unittest.main()
