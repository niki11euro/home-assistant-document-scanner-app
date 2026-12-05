"""Authenticated local calls to WE.R Lexware Upload; never retries a scan POST.

No Lexware provider key is needed here. The optional local bridge API token is
kept in request headers only and is never included in exceptions or logs.
"""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlsplit

import aiohttp


UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_RESPONSE_BYTES = 1024 * 1024
TERMINAL_STATES = frozenset({"uploaded", "duplicate", "error", "needs_review", "interrupted"})


class BridgeError(Exception):
    """Safe user-facing error; a failed POST may already have started a job."""

    def __init__(self, code: str, public_message: str, *, outcome_unknown: bool = False):
        self.code = code
        self.public_message = public_message
        self.message = public_message
        self.outcome_unknown = outcome_unknown
        super().__init__(public_message)


class LexwareBridgeClient:
    def __init__(self, base_url: str, token: str, *, request_timeout: float = 15,
                 poll_interval: float = 2):
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise BridgeError("invalid_url", "Interne Lexware-App-Adresse ist ungültig.")
        if (not isinstance(token, str) or not token.isascii() or len(token) < 32
                or any(ord(char) < 33 or ord(char) > 126 for char in token)):
            raise BridgeError("invalid_token", "Lokaler Lexware-App-Zugang ist nicht eingerichtet.")
        if request_timeout <= 0 or poll_interval <= 0:
            raise BridgeError("invalid_timeout", "Lexware-Zeitlimit ist ungültig.")
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.request_timeout = request_timeout
        self.poll_interval = poll_interval

    @staticmethod
    def _request_id(value: str) -> str:
        if not isinstance(value, str) or not UUID_RE.fullmatch(value):
            raise BridgeError("invalid_request_id", "Scan-Anfragekennung ist ungültig.")
        return value

    async def _request(self, method: str, path: str, *, request_id: str | None = None):
        is_scan = method == "POST"
        headers = {"Authorization": "Bearer " + self._token}
        if request_id is not None:
            headers["X-Scan-Request-ID"] = request_id
        timeout = aiohttp.ClientTimeout(total=self.request_timeout)
        try:
            # A fresh session prevents accidental retry policies, cookies or
            # environment proxies from changing this local, one-shot call.
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
                async with session.request(method, self.base_url + path, headers=headers,
                                           json={} if is_scan else None,
                                           allow_redirects=False) as response:
                    chunks = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        chunks.extend(chunk)
                        if len(chunks) > MAX_RESPONSE_BYTES:
                            raise BridgeError("response_too_large", "Lexware-App-Antwort ist zu groß. Auftrag bitte prüfen.",
                                              outcome_unknown=is_scan)
                    try:
                        payload = json.loads(chunks)
                    except (ValueError, UnicodeError):
                        raise BridgeError("invalid_response", "Lexware-App-Antwort ist ungültig. Auftrag bitte prüfen.",
                                          outcome_unknown=is_scan) from None
                    if not isinstance(payload, dict):
                        raise BridgeError("invalid_response", "Lexware-App-Antwort ist ungültig. Auftrag bitte prüfen.",
                                          outcome_unknown=is_scan)
                    expected = 202 if is_scan else 200
                    if response.status != expected:
                        code = payload.get("code")
                        if response.status in {401, 403}:
                            raise BridgeError("unauthorized", "Lokaler Lexware-App-Zugang wurde abgewiesen.")
                        if response.status == 409 and code == "busy":
                            raise BridgeError("busy", "In der Lexware-App läuft bereits ein Auftrag.")
                        if response.status == 409 and code == "scan_request_already_used":
                            raise BridgeError("already_started", "Diese Scan-Anfrage wurde bereits gestartet. Vorhandenen Auftrag prüfen.",
                                              outcome_unknown=True)
                        if response.status == 409 and code in {"scan_disabled", "upload_disabled"}:
                            raise BridgeError("disabled", "Scannen oder Hochladen ist in der Lexware-App gesperrt.")
                        raise BridgeError("request_failed", "Lexware-App-Aufruf fehlgeschlagen. Keine automatische Wiederholung.",
                                          outcome_unknown=is_scan)
                    return payload
        except BridgeError:
            raise
        except (aiohttp.ClientError, TimeoutError, OSError):
            raise BridgeError("connection_failed", "Lexware-App ist nicht erreichbar. Auftrag prüfen; kein Scan wird automatisch wiederholt.",
                              outcome_unknown=is_scan) from None

    async def status(self) -> dict:
        status = await self._request("GET", "/api/status")
        if (type(status.get("busy")) is not bool or not isinstance(status.get("jobs"), list)
                or not all(isinstance(job, dict) for job in status["jobs"])):
            raise BridgeError("invalid_status", "Lexware-App-Status ist ungültig.")
        return status

    async def launch_scan(self, request_id: str) -> dict:
        request_id = self._request_id(request_id)
        payload = await self._request("POST", "/api/scan", request_id=request_id)
        job = payload.get("job")
        if (not isinstance(job, dict) or not UUID_RE.fullmatch(str(job.get("id", "")))
                or job.get("scan_request_id") != request_id):
            raise BridgeError("invalid_job", "Lexware-App-Auftragsbestätigung ist ungültig. Vorhandenen Auftrag prüfen.",
                              outcome_unknown=True)
        return job

    @staticmethod
    def find_job(status: dict, request_id: str) -> dict | None:
        active = status.get("active_job")
        jobs = ([active] if isinstance(active, dict) else []) + status.get("jobs", [])
        return next((job for job in jobs if job.get("scan_request_id") == request_id), None)

    async def wait_job(self, request_id: str, timeout: float = 1200) -> dict:
        request_id = self._request_id(request_id)
        if timeout <= 0:
            raise BridgeError("invalid_timeout", "Lexware-Zeitlimit ist ungültig.")
        try:
            async with asyncio.timeout(timeout):
                while True:
                    status = await self.status()
                    job = self.find_job(status, request_id)
                    if job:
                        phase = job.get("status")
                        if phase in TERMINAL_STATES:
                            return job
                        if phase == "ready" and status.get("active_job_id") != job.get("id"):
                            return job
                    await asyncio.sleep(self.poll_interval)
        except TimeoutError:
            raise BridgeError("job_timeout", "Lexware-Auftrag läuft zu lange oder ist nicht eindeutig zuordenbar. In der Lexware-App prüfen; keine Wiederholung.",
                              outcome_unknown=True) from None
