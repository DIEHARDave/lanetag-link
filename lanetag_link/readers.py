"""Tag readers on this computer: PN532 boards and the LaneTag Bridge over
serial. The reader runs in its own thread (the vendored driver blocks) and
hands each tag to the asyncio side through a callback."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from serial.tools import list_ports

from .vendor.lanetag import decoders
from .vendor.lanetag.readers.base import ReaderError
from .vendor.lanetag.readers.pn532 import Pn532Reader
from .vendor.lanetag.tag import Tag

LOG = logging.getLogger("lanetag_link")

# USB-serial chips PN532 boards use, and boards that run the LaneTag Bridge
# (lanetag-klipper readers/detect.py PROBE_VIDS). A USB ID names the chip, not
# what is wired to it, so "Find reader" probes these only when asked to.
PROBE_VIDS = {"1a86", "10c4", "067b", "0403", "2e8a", "303a", "2886"}
BRIDGE_PRODUCT = "lanetag bridge"
KLIPPER_USB_ID = ("1d50", "614e")

POLL_INTERVAL = 0.1
SCALE_INTERVAL = 1.0
RETRY_INTERVAL = 3.0


def list_serial_ports() -> List[Dict[str, Any]]:
    """USB serial ports: path, vid, pid, product, serial, and hints."""
    out = []
    for p in list_ports.comports():
        if p.vid is None:
            continue  # Bluetooth and built-in ports
        vid, pid = "%04x" % p.vid, "%04x" % p.pid
        product = p.product or p.description or ""
        out.append({
            "path": p.device, "vid": vid, "pid": pid, "product": product,
            "serial": p.serial_number or "",
            "bridge": product.strip().lower().startswith(BRIDGE_PRODUCT),
            "klipper": (vid, pid) == KLIPPER_USB_ID,
            "probe": vid in PROBE_VIDS,
        })
    return sorted(out, key=lambda p: p["path"])


def match_port(saved: Dict[str, Any], ports: List[Dict[str, Any]]) -> Optional[str]:
    """The path of the saved reader now: the same USB device (vid, pid and
    serial number) wherever it is plugged in, else the same path."""
    if not saved:
        return None
    if saved.get("serial"):
        for p in ports:
            if (p["vid"], p["pid"], p["serial"]) == (saved.get("vid"), saved.get("pid"), saved["serial"]):
                return p["path"]
    for p in ports:
        if p["path"] == saved.get("path"):
            return p["path"]
    return None


class ReaderService:
    """One open reader. on_tag(tag, reader_name) and on_change() are called
    on the event loop. role "scale": a LaneTag Bridge used for its scale
    only (a second Bridge next to the tag reader); it is never polled for
    tags."""

    def __init__(self, loop: asyncio.AbstractEventLoop,
                 on_tag: Callable[[Tag, str], None], on_change: Callable[[], None],
                 settings: Optional[Dict[str, Any]] = None,
                 opener: Callable[..., Any] = Pn532Reader, role: str = "reader"):
        self.role = role
        self.loop = loop
        self.on_tag = on_tag
        self.on_change = on_change
        self.settings = settings or {}
        self.opener = opener
        self.path: Optional[str] = None
        self.state = "closed"    # closed, opening, connected, reconnecting
        self.name = ""
        self.error = ""
        self.bridge: Optional[Dict[str, Any]] = None
        self.scale: Optional[Dict[str, Any]] = None
        self._reader: Any = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._commands: List[Any] = []

    # --- called from the event loop -------------------------------------

    def open(self, path: str) -> None:
        self.close()
        self.path = path
        self._stop = threading.Event()
        self._set(state="opening", error="", name="", bridge=None, scale=None)
        self._thread = threading.Thread(target=self._run, args=(path, self._stop),
                                        name="lanetag-reader", daemon=True)
        self._thread.start()

    def close(self) -> None:
        if self._thread is not None:
            self._stop.set()
            self._thread.join(timeout=3)
            self._thread = None
        self.path = None
        self._set(state="closed", name="", bridge=None, scale=None)

    def snapshot(self) -> Dict[str, Any]:
        return {"path": self.path, "state": self.state, "name": self.name,
                "error": self.error, "bridge": self.bridge, "scale": self.scale}

    def forget(self) -> None:
        """Read the tag on the reader again (as if it was just put there)."""
        with self._lock:
            self._commands.append(("forget", None))

    async def scale_command(self, command: Dict[str, Any]) -> str:
        """Tare or calibrate the Bridge's scale, in the reader thread.
        Returns "" or the reason it failed."""
        if self.state != "connected":
            return "no reader is open"
        fut = self.loop.create_future()
        with self._lock:
            self._commands.append((command, fut))
        return await asyncio.wait_for(fut, 10)

    # --- reader thread -----------------------------------------------------

    def _set(self, **kw: Any) -> None:
        changed = any(getattr(self, k) != v for k, v in kw.items())
        for k, v in kw.items():
            setattr(self, k, v)
        if changed:
            self._emit(self.on_change)

    def _emit(self, fn: Callable, *args: Any) -> None:
        try:
            self.loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:
            pass  # loop closed while shutting down

    def _keysets(self, uid: bytes) -> list:
        return decoders.mifare_keysets(uid, self.settings)

    def _run(self, path: str, stop: threading.Event) -> None:
        reader = None
        last_scale = 0.0
        while not stop.is_set():
            if reader is None:
                reader = self.opener(path, keysets_for_uid=self._keysets)
                try:
                    reader.open()
                except ReaderError as e:
                    reader.close()
                    reader = None
                    self._set(state="reconnecting", error=str(e))
                    stop.wait(RETRY_INTERVAL)
                    continue
                bridge = getattr(reader, "bridge", None)
                if self.role == "scale" and not (bridge and bridge.get("protocol", 0) >= 2):
                    reader.close()
                    reader = None
                    self._set(state="reconnecting", bridge=None,
                              error="not a LaneTag Bridge with a scale (firmware 0.2.0 or later)")
                    stop.wait(RETRY_INTERVAL)
                    continue
                self._set(state="connected", error="", name=reader.describe(), bridge=bridge)
            try:
                self._run_commands(reader)
                tag = reader.poll() if self.role == "reader" else None
                if tag is not None:
                    self._emit(self.on_tag, tag, reader.describe())
                now = time.monotonic()
                if now - last_scale >= SCALE_INTERVAL and getattr(reader, "has_scale", lambda: False)():
                    last_scale = now
                    self._set(scale=reader.scale_status())
            except ReaderError as e:
                LOG.info("reader on %s: %s", path, e)
                reader.close()
                reader = None
                self._set(state="reconnecting", error=str(e), scale=None)
                stop.wait(RETRY_INTERVAL)
                continue
            stop.wait(POLL_INTERVAL)
        if reader is not None:
            reader.close()
        self._fail_commands("the reader was closed")

    def _run_commands(self, reader: Any) -> None:
        with self._lock:
            commands, self._commands = self._commands, []
        for command, fut in commands:
            if command == "forget":
                reader.forget()
                continue
            result = reader.scale_command(command)
            self._emit(_resolve, fut, result)

    def _fail_commands(self, why: str) -> None:
        with self._lock:
            commands, self._commands = self._commands, []
        for _, fut in commands:
            if fut is not None:
                self._emit(_resolve, fut, why)


def _resolve(fut: asyncio.Future, value: Any) -> None:
    if not fut.done():
        fut.set_result(value)


def find_reader(ports: List[Dict[str, Any]], opener: Callable[..., Any] = Pn532Reader) -> Optional[Dict[str, Any]]:
    """Probe the ports that may hold a reader (named Bridges first); the
    first that answers as a PN532, with its name. Blocking: run in a thread."""
    candidates = [p for p in ports if p["bridge"]] + [p for p in ports if p["probe"] and not p["bridge"]]
    for p in candidates:
        reader = opener(p["path"])
        try:
            reader.open()
            return dict(p, name=reader.describe())
        except ReaderError:
            continue
        finally:
            reader.close()
    return None
