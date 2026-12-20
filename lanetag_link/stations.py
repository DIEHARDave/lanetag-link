"""LaneTag Station Wi-Fi readers that Link drives from its own page.

The Station keeps doing the work (reading tags, sending them to its printers
with all its methods, weighing); Link shows each Station's state on its Scan
tab and passes the Scan tab's buttons on to it, through the Station's own web
API (LaneTag README, "Web API"), with its page password when it has one. Link
passes on only what the Station's Scan tab does: never its settings, Wi-Fi
or firmware updates.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import re
from typing import Any, Dict, Optional, Tuple

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=8, connect=3)
# POST /api/<action> on the Station: what its Scan tab's buttons send.
ACTIONS = {"active", "page_only", "assign", "fixed_slot", "resend", "cancel", "rescan", "clear", "scale"}
# The scale actions the Scan tab's Scale card has (no settings).
SCALE_KEYS = {"send", "undo", "tare", "calibrate"}


class StationError(Exception):
    def __init__(self, msg: str, status: int = 502):
        super().__init__(msg)
        self.status = status


def clean_host(text: str) -> str:
    """An IP address or a host name (lanetag-xxxx.local), with an optional port."""
    text = str(text or "").strip().lower()
    text = re.sub(r"^https?://", "", text).rstrip("/")
    if not text:
        raise ValueError("enter the Station's address")
    host, _, port = text.partition(":")
    if port and not (port.isdigit() and 0 < int(port) < 65536):
        raise ValueError(f"{text}: the port is a number")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*", host):
            raise ValueError(f"{text} is not an address or a host name")
    return text


class Station:
    def __init__(self, session: aiohttp.ClientSession, host: str, password: str = ""):
        self.session = session
        self.base = f"http://{host}"
        # The Station's page password, as HTTP basic auth for user "admin"
        # (built here: aiohttp's helpers differ between versions).
        self.headers = ({"Authorization": "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()}
                        if password else {})

    async def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None,
                   query: Optional[Dict[str, str]] = None) -> Tuple[int, Any]:
        kw: Dict[str, Any] = {"timeout": TIMEOUT, "headers": self.headers}
        if body is not None:
            kw["json"] = body
        if query:
            kw["params"] = query
        try:
            async with self.session.request(method, self.base + path, **kw) as r:
                if r.status == 401:
                    raise StationError("the Station wants its page password (set it on Link's Printers tab)", 401)
                try:
                    data = await r.json(content_type=None)
                except ValueError:
                    data = None
                return r.status, data
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise StationError(f"no answer from the Station at {self.base}: {e.__class__.__name__}") from e

    async def status(self) -> Dict[str, Any]:
        code, data = await self.call("GET", "/api/status")
        if code != 200 or not isinstance(data, dict) or "reader" not in data:
            raise StationError(f"{self.base} answers, but not as a LaneTag Station")
        return data


def check_action(action: str, body: Dict[str, Any]) -> Optional[str]:
    """None when Link passes this Scan-tab action on, else why not."""
    if action not in ACTIONS:
        return f"Link doesn't pass {action} on to Stations"
    if action == "scale" and not (set(body) and set(body) <= SCALE_KEYS):
        return "the scale actions are send, undo, tare and calibrate"
    return None
