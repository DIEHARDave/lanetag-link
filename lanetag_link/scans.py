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
from .spoolman import Spoolman, SpoolmanError, spool_summary
from .vendor.lanetag.scale import ScaleSync
from .vendor.lanetag import decoders
from .vendor.lanetag.tag import KIND_MIFARE_CLASSIC, KIND_TYPE4, KIND_TYPE5, Tag

LOG = logging.getLogger("lanetag_link")

HISTORY = 20
PAGE_ONLY = "page"  # the target "This page only (test scans)"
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


class _Ref:
    """What lanetag-klipper's ScaleSync wants of a scan."""

    def __init__(self, t: float):
        self.time = t
        self.can_weigh = False
        self.spoolman_note = ""


DEFAULT_SCALE = {"auto_send": True, "min_weight": 50, "window": 120}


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
        self.spoolman: Optional[Spoolman] = None
        self._refs: Dict[int, _Ref] = {}
        self._bodies: Dict[int, Dict[str, Any]] = {}
        self._before: Dict[int, Dict[str, Any]] = {}  # spool before a scan's weights, for Undo  # raw reads, for "Send to printer again"
        self._weighing = False
        self.configure_scale(DEFAULT_SCALE)

    def configure_scale(self, opts: Dict[str, Any]) -> None:
        o = dict(DEFAULT_SCALE, **(opts or {}))
        status = getattr(getattr(self, "sync", None), "status", None)
        self.sync = ScaleSync(auto_send=bool(o["auto_send"]), min_weight=int(o["min_weight"]),
                              window=float(o["window"]))
        self.sync.update(status)

    def set_spoolman(self, url: str) -> None:
        self.spoolman = Spoolman(self.session, url) if url else None

    def _task(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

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
        entry.update(id=next(self._ids), time=time.time(), reader=reader, sent=None,
                     spool=None, spoolman_note="", weight=None)
        self._refs[entry["id"]] = _Ref(entry["time"])
        self.scans.insert(0, entry)
        for old in self.scans[HISTORY:]:
            self._refs.pop(old["id"], None)
            self._bodies.pop(old["id"], None)
            self._before.pop(old["id"], None)
        del self.scans[HISTORY:]
        self.publish("scan", entry)
        if tag.incomplete:
            return entry
        if tag.kind in SENDABLE_KINDS:
            self._bodies[entry["id"]] = tag_to_json(tag, reader)
        if self.page_only:
            entry["page_only"] = True  # test scans: shown on the page, sent nowhere
            return entry
        if self.spoolman is not None:
            self._task(self.find_spool(entry))
        if self.target.get("printer") and entry["id"] in self._bodies:
            self._task(self.send(entry, self.target["printer"], self._body(entry["id"])))
        return entry

    def _body(self, scan_id: int) -> Dict[str, Any]:
        body = dict(self._bodies[scan_id])
        if self.target.get("slot"):
            body["slot"] = int(self.target["slot"])
        return body

    async def resend(self, scan_id: int) -> Dict[str, Any]:
        """Send a scan to the target printer again (its prompt timed out, or
        the target changed)."""
        entry = next((e for e in self.scans if e["id"] == scan_id), None)
        if entry is None or scan_id not in self._bodies:
            raise LookupError("that scan is gone")
        if not self.target.get("printer"):
            raise ValueError("pick a printer under Send scans to first")
        await self.send(entry, self.target["printer"], self._body(scan_id))
        return entry

    # --- Spoolman and the scale ------------------------------------------------

    async def find_spool(self, entry: Dict[str, Any], spool_id: Any = None) -> None:
        """The scan's Spoolman spool: the one the tag names, else the one its
        UID is bound to (card_uids, nfc_id or Spoolman's tag list)."""
        sm = self.spoolman
        if sm is None or entry.get("spool"):
            return
        spool_id = spool_id or (entry.get("filament") or {}).get("spool_id")
        try:
            spool = await sm.get_spool(spool_id) if spool_id else await sm.find_spool_by_uid(entry["uid"])
        except SpoolmanError as e:
            entry["spoolman_note"] = str(e)
            spool = None
        else:
            if spool is None:
                entry["spoolman_note"] = "not in Spoolman"
        ref = self._refs.get(entry["id"])
        if spool is not None:
            entry["spool"] = spool_summary(spool)
            entry["spoolman_note"] = ""
            if ref is not None:
                ref.can_weigh = True
        if ref is not None:
            ref.spoolman_note = entry["spoolman_note"]
        self.publish("scan", entry)
        self.check_scale()

    def on_scale(self, status: Optional[Dict[str, Any]]) -> None:
        """A new scale status from the reader thread."""
        self.sync.update(status)
        self.check_scale()

    def scale_summary(self) -> Optional[Dict[str, Any]]:
        return self.sync.summary()

    @property
    def page_only(self) -> bool:
        """Target "This page only": test scans, no printer, no Spoolman, no weights."""
        return self.target.get("printer") == PAGE_ONLY

    def check_scale(self) -> None:
        if self._weighing or not self.scans or self.spoolman is None or self.page_only:
            return
        entry = self.scans[0]
        ref = self._refs.get(entry["id"])
        grams = self.sync.due(ref) if ref is not None else None
        if grams is not None:
            self._task(self.send_weight(entry, grams))

    async def weigh(self, scan_id: int) -> Dict[str, Any]:
        """Send the weight on the pan for a scan now (the page's button)."""
        entry = next((e for e in self.scans if e["id"] == scan_id), None)
        if entry is None:
            raise LookupError("that scan is gone")
        if self.spoolman is None:
            raise ValueError("set up Spoolman first")
        if self.page_only or entry.get("page_only"):
            raise ValueError("test scans (This page only): weights are not sent; pick a printer or Spoolman only first")
        grams, why = self.sync.manual(self._refs.get(scan_id))
        if grams is None:
            raise ValueError(why)
        await self.send_weight(entry, grams)
        return entry

    async def send_weight(self, entry: Dict[str, Any], grams: int) -> None:
        self._weighing = True
        ref = self._refs.get(entry["id"])
        spool_id = (entry.get("spool") or {}).get("id")
        try:
            # Keep what the spool had before this scan's first weight, for Undo.
            if entry["id"] not in self._before:
                before = await self.spoolman.get_spool(spool_id)
                self._before[entry["id"]] = {"spool_id": spool_id, "used_weight": float(before.get("used_weight") or 0),
                                             "remaining_weight": before.get("remaining_weight")}
            spool = await self.spoolman.measure(spool_id, grams)
            entry["spool"] = spool_summary(spool)
            left = entry["spool"].get("remaining_weight")
            msg = f"{grams} g on the scale" + (f": {left} g of filament left" if left is not None else "")
            ok = True
        except SpoolmanError as e:
            msg, ok = str(e), False
        finally:
            self._weighing = False
        if ref is not None:
            self.sync.record(ref, grams, ok, msg, spool_id)
        entry["weight"] = {"grams": grams, "ok": ok, "message": msg, "time": time.time(),
                           "can_undo": entry["id"] in self._before}
        self.publish("scan", entry)

    async def undo_weight(self, scan_id: int) -> Dict[str, Any]:
        """Put the spool back to what it had before this scan's weights went
        to Spoolman (the wrong spool was on the scale)."""
        entry = next((e for e in self.scans if e["id"] == scan_id), None)
        if entry is None:
            raise LookupError("that scan is gone")
        before = self._before.get(scan_id)
        if before is None or self.spoolman is None:
            raise ValueError("no weight from this scan to undo")
        try:
            spool = await self.spoolman.patch_spool(before["spool_id"], {"used_weight": before["used_weight"]})
        except SpoolmanError as e:
            raise ValueError(str(e))
        del self._before[scan_id]
        entry["spool"] = spool_summary(spool)
        left = entry["spool"].get("remaining_weight")
        entry["weight"] = {"grams": None, "ok": True, "undone": True, "can_undo": False, "time": time.time(),
                           "message": "Weight undone" + (f": back to {left} g of filament left" if left is not None else "")}
        # The weight on the pan now counts as already sent for this scan, so
        # it is not sent again on its own; a new weight (a lifted spool) is.
        self.publish("scan", entry)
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
                # The printer may know the spool when Link did not (it can
                # match by filament too): weigh that one.
                printer_spool = (remote.get("scan") or {}).get("spool_id")
                if printer_spool and not entry.get("spool") and self.spoolman is not None:
                    self._task(self.find_spool(entry, printer_spool))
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
