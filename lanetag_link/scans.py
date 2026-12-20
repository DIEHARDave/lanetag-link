"""Scans: what a reader read, what it decodes to, and where it was sent.

A printer with LaneTag for Klipper gets the raw read (docs/remote-api.md in
lanetag-klipper) and decodes it itself, as it does for the Station Wi-Fi.
Link decodes too, only to show the tag on its own page."""

from __future__ import annotations

import asyncio
import base64
import itertools
import logging
import time
from typing import Any, Callable, Dict, List, Optional

import aiohttp

from .moonraker import Moonraker, MoonrakerError
from .vendor.lanetag import decoders
from .vendor.lanetag.tag import KIND_MIFARE_CLASSIC, KIND_TYPE4, KIND_TYPE5, Tag

LOG = logging.getLogger("lanetag_link")

HISTORY = 20
OUTCOME_WAIT = 15.0
OUTCOME_POLL = 0.4
# The plugin's object and endpoint names, newest first: lanetag_klipper from
# 0.12, ff_nfc before it (flsun_nfc on the T1, zmod_nfc / kiln_nfc earlier).
PLUGIN_NAMES = ("lanetag_klipper", "ff_nfc", "flsun_nfc", "zmod_nfc", "kiln_nfc")
SENDABLE_KINDS = ("type2", KIND_MIFARE_CLASSIC, KIND_TYPE4, KIND_TYPE5)


def tag_to_json(tag: Tag, reader: str, slot: Optional[int] = None) -> Dict[str, Any]:
    """The body of POST /printer/lanetag_klipper/scan for a tag."""
    body: Dict[str, Any] = {
        "reader": ("LaneTag Link " + reader)[:64],
        "uid": tag.uid_hex,
        "kind": tag.kind,
        "memory": base64.b64encode(tag.memory).decode("ascii"),
        "incomplete": bool(tag.incomplete),
    }
    if tag.sak is not None:
        body["sak"] = tag.sak
    if tag.atqa:
        body["atqa"] = tag.atqa.hex().upper()
    if tag.kind == KIND_MIFARE_CLASSIC:
        body["sector_keys"] = {str(s): n for s, n in sorted(tag.sector_keys.items())}
    if tag.kind == KIND_TYPE4 and tag.ndef:
        body["ndef"] = base64.b64encode(tag.ndef).decode("ascii")
    if tag.kind == KIND_TYPE5:
        body["block_size"] = tag.block_size
    if slot:
        body["slot"] = int(slot)
    return body


def summarize(tag: Tag, settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """What the page shows for a tag."""
    out: Dict[str, Any] = {"uid": tag.uid_hex, "kind": tag.kind, "describe": tag.describe(),
                           "incomplete": bool(tag.incomplete), "filament": None, "title": ""}
    if tag.incomplete:
        return out
    try:
        filament, _ = decoders.decode(tag, settings or {})
    except Exception:  # a decoder bug must not lose the scan
        LOG.exception("decoding %s", tag.uid_hex)
        filament = None
    if filament is not None:
        out["filament"] = filament.as_dict()
        out["title"] = filament.title()
    return out


class PrinterPlugin:
    """LaneTag for Klipper on one printer, through Moonraker."""

    def __init__(self, mr: Moonraker):
        self.mr = mr
        self.name: Optional[str] = None

    async def plugin_name(self) -> str:
        if self.name:
            return self.name
        objects = await self.mr.result("GET", "/printer/objects/list")
        have = set((objects or {}).get("objects") or [])
        for n in PLUGIN_NAMES:
            if n in have:
                self.name = n
                return n
        raise MoonrakerError("LaneTag for Klipper is not on this printer (or Klipper is not ready)", 404)

    async def call(self, endpoint: str, body: Optional[Dict[str, Any]] = None, method: str = "POST") -> Any:
        name = await self.plugin_name()
        kw = {} if method == "GET" else {"json": body or {}}
        return await self.mr.result(method, f"/printer/{name}/{endpoint}", **kw)

    async def remote(self) -> Dict[str, Any]:
        name = await self.plugin_name()
        r = await self.mr.result("GET", f"/printer/objects/query?{name}=remote")
        return (((r or {}).get("status") or {}).get(name) or {}).get("remote") or {}


class ScanHub:
    """The last scans, the printer they go to, and listeners for /api/events."""

    def __init__(self, session: aiohttp.ClientSession, plugin_for: Callable[[str], PrinterPlugin],
                 settings: Optional[Dict[str, Any]] = None):
        self.session = session
        self.plugin_for = plugin_for
        self.settings = settings or {}
        self.scans: List[Dict[str, Any]] = []
        self.target: Dict[str, Any] = {"printer": "", "slot": 0}
        self._ids = itertools.count(1)
        self._listeners: List[asyncio.Queue] = []
        self._tasks: set = set()

    # --- events --------------------------------------------------------------

    def listen(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        self._listeners.append(q)
        return q

    def unlisten(self, q: asyncio.Queue) -> None:
        if q in self._listeners:
            self._listeners.remove(q)

    def publish(self, kind: str, data: Any) -> None:
        for q in list(self._listeners):
            try:
                q.put_nowait({"event": kind, "data": data})
            except asyncio.QueueFull:
                pass  # a stuck page misses events; it reloads state on reconnect

    # --- scans ---------------------------------------------------------------

    def on_tag(self, tag: Tag, reader: str) -> Dict[str, Any]:
        entry = summarize(tag, self.settings)
        entry.update(id=next(self._ids), time=time.time(), reader=reader, sent=None)
        self.scans.insert(0, entry)
        del self.scans[HISTORY:]
        self.publish("scan", entry)
        if self.target.get("printer") and not tag.incomplete and tag.kind in SENDABLE_KINDS:
            body = tag_to_json(tag, reader, self.target.get("slot") or None)
            task = asyncio.ensure_future(self.send(entry, self.target["printer"], body))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return entry

    async def send(self, entry: Dict[str, Any], printer_id: str, body: Dict[str, Any]) -> None:
        sent: Dict[str, Any] = {"printer": printer_id, "state": "sending", "outcome": "", "message": ""}
        entry["sent"] = sent
        self.publish("scan", entry)
        try:
            plugin = self.plugin_for(printer_id)
            r = await plugin.call("scan", body) or {}
            if not r.get("accepted"):
                sent.update(state="done", outcome=r.get("outcome") or "refused")
                return
            remote = await self._wait_outcome(plugin, r.get("id"))
            if remote is None:
                sent.update(state="done", outcome="unknown",
                            message="the printer took the scan but did not say what it did with it")
            else:
                sent.update(state="done", outcome=remote.get("outcome") or "",
                            message=remote.get("message") or remote.get("error") or "",
                            spoolman=remote.get("spoolman") or "", scan=remote.get("scan"),
                            slot=remote.get("slot"))
        except KeyError:
            sent.update(state="failed", message="that printer is no longer on Link's list")
        except MoonrakerError as e:
            sent.update(state="failed", message=str(e))
        finally:
            self.publish("scan", entry)

    async def _wait_outcome(self, plugin: PrinterPlugin, scan_id: Any) -> Optional[Dict[str, Any]]:
        deadline = time.monotonic() + OUTCOME_WAIT
        while time.monotonic() < deadline:
            remote = await plugin.remote()
            if remote.get("id") == scan_id and remote.get("outcome"):
                return remote
            await asyncio.sleep(OUTCOME_POLL)
        return None

    async def close(self) -> None:
        for t in list(self._tasks):
            t.cancel()
