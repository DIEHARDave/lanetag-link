"""Spoolman, talked to directly (not through a printer's Moonraker proxy):
find it, look a tag's spool up by UID, and send a spool's weight."""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import aiohttp

from .moonraker import Moonraker, MoonrakerError
from .vendor.lanetag.spoolman import normalize_uid, spool_color, spool_title, spool_uids

TIMEOUT = aiohttp.ClientTimeout(total=10, connect=3)
DEFAULT_PORT = 7912


class SpoolmanError(Exception):
    pass


def clean_url(text: str) -> str:
    """'192.168.1.206', '192.168.1.206:7912' or 'http://host:7912/' -> 'http://host:7912'."""
    text = str(text or "").strip().rstrip("/")
    if not text:
        raise SpoolmanError("enter Spoolman's address")
    if "://" not in text:
        text = "http://" + text
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SpoolmanError(f"{text} is not a web address")
    if parts.path not in ("", "/") or parts.query:
        raise SpoolmanError("give Spoolman's address only, like http://192.168.1.206:7912")
    host = parts.hostname if ":" not in parts.hostname else f"[{parts.hostname}]"
    return f"{parts.scheme}://{host}:{parts.port or DEFAULT_PORT}"


class Spoolman:
    def __init__(self, session: aiohttp.ClientSession, url: str):
        self.session = session
        self.url = url.rstrip("/")

    async def request(self, method: str, path: str, **kw) -> Any:
        try:
            async with self.session.request(method, self.url + "/api" + path, timeout=TIMEOUT, **kw) as r:
                try:
                    body = await r.json(content_type=None)
                except ValueError:
                    body = None
                if r.status >= 400:
                    detail = body.get("message") if isinstance(body, dict) else ""
                    raise SpoolmanError(f"Spoolman answered HTTP {r.status} {detail or ''}".strip())
                return body
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise SpoolmanError(f"no answer from Spoolman at {self.url}: {e.__class__.__name__}") from e

    async def info(self) -> Dict[str, Any]:
        info = await self.request("GET", "/v1/info")
        if not isinstance(info, dict) or "version" not in info:
            raise SpoolmanError(f"{self.url} answers, but not as Spoolman")
        return info

    async def get_spool(self, spool_id: int) -> Dict[str, Any]:
        spool = await self.request("GET", f"/v1/spool/{int(spool_id)}")
        if not isinstance(spool, dict) or "id" not in spool:
            raise SpoolmanError(f"Spoolman has no spool {spool_id}")
        return spool

    async def find_spool_by_uid(self, uid: str) -> Optional[Dict[str, Any]]:
        want = normalize_uid(uid)
        for spool in await self.request("GET", "/v1/spool", params={"allow_archived": "false"}) or []:
            if want in spool_uids(spool):
                return spool
        return None

    async def measure(self, spool_id: int, grams: float) -> Dict[str, Any]:
        """The spool weighs grams with its empty spool; Spoolman keeps the
        rest as the filament left (as lanetag-klipper's measure_spool)."""
        spool = await self.request("PUT", f"/v1/spool/{int(spool_id)}/measure", json={"weight": grams})
        if not isinstance(spool, dict) or "id" not in spool:
            raise SpoolmanError(f"Spoolman did not take the weight of spool {spool_id}")
        return spool


    async def patch_spool(self, spool_id: int, fields: Dict[str, Any]) -> Dict[str, Any]:
        spool = await self.request("PATCH", f"/v1/spool/{int(spool_id)}", json=fields)
        if not isinstance(spool, dict) or "id" not in spool:
            raise SpoolmanError(f"Spoolman did not update spool {spool_id}")
        return spool


def spool_summary(spool: Dict[str, Any]) -> Dict[str, Any]:
    """What the page shows for a spool."""
    out = {"id": spool.get("id"), "title": spool_title(spool), "color": spool_color(spool)}
    for k in ("remaining_weight", "used_weight", "initial_weight", "spool_weight"):
        if spool.get(k) is not None:
            out[k] = round(float(spool[k]))
    return out


async def candidates(session: aiohttp.ClientSession, printers: List[Dict[str, Any]],
                     found: List[Dict[str, Any]], api_key=lambda pid: "") -> List[Dict[str, Any]]:
    """Spoolman addresses this network already uses: each printer's
    Moonraker [spoolman] server, and Spoolman servers discovery found.
    [{url, sources: [names]}], the most used first."""
    seen: Dict[str, List[str]] = {}

    def add(url: str, source: str) -> None:
        try:
            url = clean_url(url)
        except SpoolmanError:
            return
        if source not in seen.setdefault(url, []):
            seen[url].append(source)

    async def from_printer(p: Dict[str, Any]) -> None:
        mr = Moonraker(session, p["host"], int(p.get("moonraker_port") or 7125), api_key(p["id"]))
        try:
            cfg = await mr.result("GET", "/server/config")
        except MoonrakerError:
            return
        server = (((cfg or {}).get("config") or {}).get("spoolman") or {}).get("server")
        if server:
            add(server, p.get("ui_name") or p.get("name") or p["host"])

    await asyncio.gather(*(from_printer(p) for p in printers if p.get("kind") == "moonraker"))
    for f in found:
        if f.get("kind") == "spoolman":
            add(f"http://{f['host']}:{f.get('port') or DEFAULT_PORT}", "found on the network")
    return [{"url": u, "sources": s} for u, s in sorted(seen.items(), key=lambda kv: -len(kv[1]))]
