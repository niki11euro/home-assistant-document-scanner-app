"""HP's local WalkupScan receiver; never creates a scanner job itself.

Protocol reference (independent implementation):
https://github.com/manuc66/node-hp-scan-to/tree/master/protocol_doc
The exact printer uses WalkupScan, not the newer WalkupScanToComp API.
"""
import asyncio
import contextlib
import json
import re
import time
import uuid
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

import aiohttp

EVENT_NS = "http://www.hp.com/schemas/imaging/con/ledm/events/2007/09/16"
DD_NS = "http://www.hp.com/schemas/imaging/con/dictionaries/1.0/"
HOST_NS = "http://www.hp.com/schemas/imaging/con/dictionaries/2009/04/06"
WALKUP_NS = "http://www.hp.com/schemas/imaging/con/rest/walkupscan/2009/09/21"
DESTINATIONS = "/WalkupScan/WalkupScanDestinations"
EVENTS = "/EventMgmt/EventTable"
MAX_XML = 128 * 1024
MAX_SEEN = 2048


class WalkupError(Exception):
    """Only a non-sensitive error code is exposed to the UI."""


def _xml(payload):
    if len(payload) > MAX_XML or re.search(br"<!\s*(?:DOCTYPE|ENTITY)", payload, re.I):
        raise WalkupError("invalid_printer_xml")
    try:
        return ET.fromstring(payload)
    except ET.ParseError as exc:
        raise WalkupError("invalid_printer_xml") from exc


def _text(element, tag):
    found = element.find(tag)
    return (found.text or "").strip() if found is not None else ""


class WalkupListener:
    """Register two owned panel destinations and deliver fresh button events.

    ``callback(request_id, target_key)`` is awaited once per valid event. It
    must finish only after the operation is durably accepted/completed. There
    is deliberately no retry of callbacks, scans, or uploads. A connection
    loss establishes a fresh event baseline instead of replaying old scans.
    ``start`` only schedules the connection task and returns immediately.
    """

    def __init__(self, printer_url, destinations, callback, *, state_path,
                 enabled=True, poll_seconds=25, refresh_seconds=60):
        parsed = urlsplit(printer_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.path not in ("", "/")
                or parsed.query or parsed.fragment):
            raise ValueError("Invalid printer URL")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("Invalid printer port") from exc
        if not destinations or len(destinations) > 2:
            raise ValueError("One or two destinations required")
        for key, name in destinations.items():
            if (not re.fullmatch(r"[a-z][a-z0-9_]{0,20}", key)
                    or not isinstance(name, str) or not 1 <= len(name) <= 32
                    or any(ord(char) < 32 or ord(char) > 126 for char in name)):
                raise ValueError("Invalid destination")
        self.base = f"{parsed.scheme}://{parsed.netloc}"
        self._origin = self._url_origin(parsed)
        self.destinations = dict(destinations)
        self.callback = callback
        self.state_path = Path(state_path)
        self.enabled = bool(enabled)
        self.poll_seconds = min(25, max(1, int(poll_seconds)))
        self.refresh_seconds = max(5, int(refresh_seconds))
        self._owner, self._owned = self._load_state()
        self._session = None
        self._task = None
        self._ready = False
        self._error = None
        self._last_event = None
        self._epoch = uuid.uuid4().hex
        self._etag = None
        self._seen = set()
        self._seen_order = deque()
        self._phase = "disabled" if not self.enabled else "stopped"

    @staticmethod
    def _url_origin(parsed):
        return (parsed.scheme.lower(), parsed.hostname.lower(),
                parsed.port or (443 if parsed.scheme == "https" else 80))

    def _path(self, uri):
        """Only exact UUID resources on this printer can ever be requested."""
        if not isinstance(uri, str) or len(uri) > 512:
            raise WalkupError("invalid_destination_uri")
        parsed = urlsplit(uri)
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise WalkupError("invalid_destination_uri")
        if parsed.netloc:
            try:
                matches_origin = self._url_origin(parsed) == self._origin
            except ValueError:
                matches_origin = False
            if not matches_origin:
                raise WalkupError("invalid_destination_uri")
        if not parsed.netloc and (parsed.scheme or not uri.startswith("/")):
            raise WalkupError("invalid_destination_uri")
        prefix = DESTINATIONS + "/"
        if not parsed.path.startswith(prefix):
            raise WalkupError("invalid_destination_uri")
        identifier = parsed.path[len(prefix):]
        try:
            canonical = str(uuid.UUID(identifier))
        except (ValueError, AttributeError) as exc:
            raise WalkupError("invalid_destination_uri") from exc
        if canonical != identifier.lower():
            raise WalkupError("invalid_destination_uri")
        return prefix + canonical

    def _hostname(self, key):
        # The Deskjet 3050A displays Hostname, not dd:Name, in its computer
        # picker. Keep that label short; ownership lives in dd:Name instead.
        return {"documents": "Dokumente", "lexware": "Lexware"}.get(key, key)

    def _registration_name(self, key):
        # HP accepts at most 31 ASCII characters here. The owner marker also
        # reconciles a successful POST whose response was lost, without
        # adopting a different receiver with the same visible computer name.
        friendly = self.destinations[key][:12].rstrip()
        return f"{friendly} [{self._owner.hex[:16]}]"

    def _legacy_matches(self, item, key):
        # A legacy hostname alone is not proof: migration may delete only the
        # exact resource previously recorded by this installation.
        return (item["path"] == self._owned.get(key)
                and item["name"] == self.destinations[key]
                and item["hostname"].casefold() == f"ha-scan-{self._owner.hex[:16]}-{key}")

    def _load_state(self):
        if self.state_path.exists():
            if self.state_path.is_symlink() or self.state_path.stat().st_size > 64 * 1024:
                raise ValueError("Invalid walkup state file")
            try:
                raw = json.loads(self.state_path.read_text())
                owner = uuid.UUID(raw["owner_id"])
                owned = {key: self._path(uri) for key, uri in raw.get("destinations", {}).items()
                         if key in self.destinations}
                return owner, owned
            except (ValueError, TypeError, KeyError, WalkupError) as exc:
                raise ValueError("Invalid walkup state file") from exc
        return uuid.uuid4(), {}

    def _save_state(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        if self.state_path.is_symlink():
            raise WalkupError("invalid_state_file")
        temporary = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        if temporary.exists() and temporary.is_symlink():
            raise WalkupError("invalid_state_file")
        temporary.write_text(json.dumps({"owner_id": str(self._owner),
                                        "destinations": self._owned}))
        temporary.chmod(0o600)
        temporary.replace(self.state_path)

    def health(self):
        return {"enabled": self.enabled, "ready": self._ready, "phase": self._phase,
                "error": self._error, "last_event": self._last_event,
                "destinations": [{"key": key, "name": name,
                                  "uri": self._owned.get(key),
                                  "registered": self._ready and key in self._owned}
                                 for key, name in self.destinations.items()]}

    async def start(self):
        if not self.enabled or self._task is not None:
            return
        self._save_state()  # Persist ownership before any printer mutation.
        self._session = aiohttp.ClientSession(trust_env=False)
        self._phase = "connecting"
        self._task = asyncio.create_task(self._run(), name="hp-walkup")

    async def stop(self, *, unregister=True):
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._ready = False
        if self._session is not None:
            if unregister:
                with contextlib.suppress(asyncio.TimeoutError, WalkupError, aiohttp.ClientError):
                    await asyncio.wait_for(self._unregister_owned(), timeout=7)
            await self._session.close()
            self._session = None
        self._phase = "disabled" if not self.enabled else "stopped"

    async def _request(self, method, path, *, headers=None, data=None, timeout=5):
        if (path != DESTINATIONS and path != EVENTS and not path.startswith(EVENTS + "?")):
            path = self._path(path)
        async with self._session.request(method, self.base + path, headers=headers,
                                         data=data, allow_redirects=False,
                                         timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            payload = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                payload.extend(chunk)
                if len(payload) > MAX_XML:
                    raise WalkupError("printer_response_too_large")
            return response.status, dict(response.headers), bytes(payload)

    async def _listed(self):
        status, _, payload = await self._request("GET", DESTINATIONS)
        if status != 200:
            raise WalkupError("destination_list_unavailable")
        root = _xml(payload)
        if root.tag != f"{{{WALKUP_NS}}}WalkupScanDestinations":
            raise WalkupError("unexpected_destination_schema")
        found = []
        for destination in root.findall(f"{{{WALKUP_NS}}}WalkupScanDestination"):
            try:
                path = self._path(_text(destination, f"{{{DD_NS}}}ResourceURI"))
            except WalkupError:
                continue  # Foreign/invalid data never becomes a request URL.
            found.append({"path": path, "name": _text(destination, f"{{{DD_NS}}}Name"),
                          "hostname": _text(destination, f"{{{HOST_NS}}}Hostname")})
        return found

    def _matches(self, item, key):
        return (item["name"] == self._registration_name(key)
                and item["hostname"].casefold() == self._hostname(key).casefold())

    def _registration_xml(self, key):
        root = ET.Element("WalkupScanDestination", {"xmlns": WALKUP_NS,
            "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance",
            "xsi:schemaLocation": WALKUP_NS + " WalkupScanDestinations.xsd"})
        ET.SubElement(root, "Hostname", {"xmlns": HOST_NS}).text = self._hostname(key)
        ET.SubElement(root, "Name", {"xmlns": DD_NS}).text = self._registration_name(key)
        ET.SubElement(root, "LinkType").text = "Network"
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    async def _ensure_destinations(self):
        listed = await self._listed()
        for key in self.destinations:
            legacy = [item for item in listed if self._legacy_matches(item, key)]
            if len(legacy) > 1:
                raise WalkupError("duplicate_legacy_destination")
            if legacy:
                old_path = legacy[0]["path"]
                status, _, _ = await self._request("DELETE", old_path)
                if status not in (200, 202, 204, 404):
                    raise WalkupError("legacy_destination_removal_failed")
                listed = await self._listed()
                if any(item["path"] == old_path for item in listed):
                    raise WalkupError("legacy_destination_removal_unconfirmed")
            matches = [item for item in listed if self._matches(item, key)]
            if len(matches) > 1:
                raise WalkupError("duplicate_owned_destination")
            if matches:
                self._owned[key] = matches[0]["path"]
                continue
            # A POST is attempted once. Unknown results are reconciled by GET
            # at the next connection attempt, never blindly retried.
            status, headers, _ = await self._request("POST", DESTINATIONS,
                headers={"Content-Type": "text/xml"}, data=self._registration_xml(key))
            if status != 201:
                raise WalkupError("destination_registration_failed")
            path = self._path(headers.get("Location", ""))
            self._owned[key] = path
            self._save_state()
            listed = await self._listed()
            if not any(item["path"] == path and self._matches(item, key) for item in listed):
                raise WalkupError("destination_registration_unconfirmed")
        self._save_state()

    async def _unregister_owned(self):
        listed = await self._listed()
        for key, path in self._owned.items():
            if any(item["path"] == path and (self._matches(item, key) or self._legacy_matches(item, key))
                   for item in listed):
                await self._request("DELETE", path, timeout=2)

    def _remember(self, token):
        if token in self._seen:
            return False
        self._seen.add(token)
        self._seen_order.append(token)
        while len(self._seen_order) > MAX_SEEN:
            self._seen.discard(self._seen_order.popleft())
        return True

    async def _events(self, *, baseline=False):
        path = EVENTS if baseline else EVENTS + f"?timeout={self.poll_seconds * 10}"
        headers = {} if baseline or not self._etag else {"If-None-Match": self._etag}
        status, response_headers, payload = await self._request("GET", path, headers=headers,
                                                               timeout=self.poll_seconds + 5)
        if status == 304 and not baseline:
            return []
        if status != 200:
            raise WalkupError("event_table_unavailable")
        tag = response_headers.get("Etag") or response_headers.get("ETag")
        if not tag or len(tag) > 256 or "\r" in tag or "\n" in tag:
            raise WalkupError("event_etag_missing")
        root = _xml(payload)
        if root.tag != f"{{{EVENT_NS}}}EventTable":
            raise WalkupError("unexpected_event_schema")
        events = []
        for element in root.findall(f"{{{EVENT_NS}}}Event"):
            category = _text(element, f"{{{DD_NS}}}UnqualifiedEventCategory")
            stamp = _text(element, f"{{{DD_NS}}}AgingStamp")
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", stamp):
                continue
            uri = ""
            part = element.find(f"{{{EVENT_NS}}}Payload")
            if part is not None:
                uri = _text(part, f"{{{DD_NS}}}ResourceURI")
            if category == "ScanEvent":
                try:
                    uri = self._path(uri)
                except WalkupError:
                    continue
            else:
                uri = ""
            token = (category, stamp, uri)
            fresh = self._remember(token)
            if fresh and not baseline:
                events.append((category, stamp, uri))
        self._etag = tag
        return events

    async def _dispatch(self, events):
        for category, stamp, uri in events:
            if category != "ScanEvent":
                continue
            try:
                path = self._path(uri)
            except WalkupError:
                continue
            key = next((key for key, owned in self._owned.items() if owned == path), None)
            if key is None:
                continue
            request_id = str(uuid.uuid5(self._owner, f"{self._epoch}|{stamp}|{path}"))
            self._last_event = {"target": key, "time": time.time(), "state": "accepted"}
            try:
                await self._validate_selection(path, key)
                await self.callback(request_id, key)
            except asyncio.CancelledError:
                raise
            except Exception:
                # The event remains consumed even if a downstream result is
                # unknown; automated retries could duplicate a Lexware upload.
                self._last_event["state"] = "failed"
                self._error = "scan_handler_failed"
            else:
                self._last_event["state"] = "completed"
                self._error = None

    async def _validate_selection(self, path, key):
        status, _, payload = await self._request("GET", path)
        if status != 200:
            raise WalkupError("scan_selection_unconfirmed")
        root = _xml(payload)
        tag = f"{{{WALKUP_NS}}}WalkupScanDestination"
        selections = [root] if root.tag == tag else root.findall(tag)
        for selected in selections:
            try:
                selected_path = self._path(_text(selected, f"{{{DD_NS}}}ResourceURI"))
            except WalkupError:
                continue
            item = {"path": selected_path, "name": _text(selected, f"{{{DD_NS}}}Name"),
                    "hostname": _text(selected, f"{{{HOST_NS}}}Hostname")}
            shortcut = selected.find(f"{{{WALKUP_NS}}}WalkupScanSettings/{{{WALKUP_NS}}}Shortcut")
            if (selected_path == path and self._matches(item, key) and shortcut is not None
                    and shortcut.text and 0 < len(shortcut.text.strip()) <= 64):
                return
        raise WalkupError("scan_selection_unconfirmed")

    async def _run(self):
        while True:
            try:
                self._ready = False
                self._phase = "connecting"
                await self._events(baseline=True)
                await self._ensure_destinations()
                await self._events(baseline=True)
                self._ready = True
                self._phase = "listening"
                self._error = None
                refreshed = time.monotonic()
                while True:
                    events = await self._events()
                    if any(category == "PowerUpEvent" for category, _, _ in events):
                        self._epoch = uuid.uuid4().hex
                        self._seen.clear()
                        self._seen_order.clear()
                        break  # New printer boot: re-register and baseline.
                    await self._dispatch(events)
                    if time.monotonic() - refreshed >= self.refresh_seconds:
                        await self._ensure_destinations()
                        refreshed = time.monotonic()
                    # Some firmware returns immediately even with long-poll;
                    # keep requests bounded in that case, without cron scans.
                    await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._ready = False
                self._phase = "reconnecting"
                self._error = str(exc) if isinstance(exc, WalkupError) else "printer_unavailable"
                await asyncio.sleep(5)
