"""Finding printers on the network.

A port of LaneTag Station's src/discovery.cpp:

- Flashforge's UDP discovery (broadcast to 48899 and multicast
  225.0.0.9:19000; the printer answers with its name, product ID and
  serial number). Zmod with the native screen off doesn't answer; the
  sweep finds it.
- Bambu printers' SSDP NOTIFY on UDP 2021.
- A TCP sweep of each local /24 on Moonraker's 7125, then Creality's
  9999, Anycubic's 18910 and Spoolman's 7912 on hosts that answered.

Moonraker printers are told apart by their Klipper objects, as the
Station does. A Moonraker that answers 401 is listed too: that is the
case Link can fix (see access.py).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import struct
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional

import aiohttp

from .moonraker import Moonraker, MoonrakerError

FF_DISCOVERY_PORT = 48899
FF_MULTICAST = ("225.0.0.9", 19000)
FF_REQUEST = bytes([0x77, 0x77, 0x77, 0x2E, 0x75, 0x73, 0x72, 0x22, 0x65, 0x36, 0xC0]) + bytes(9)
BAMBU_SSDP_PORT = 2021
BAMBU_GROUP = "239.255.255.250"
MOONRAKER_PORT = 7125
CREALITY_PORT = 9999
ANYCUBIC_PORT = 18910
SPOOLMAN_PORT = 7912
STATION_PORT = 80        # a LaneTag Station Wi-Fi's page and API

PARALLEL = 64
CONNECT_TIMEOUT = 0.6
RETRY_TIMEOUT = 1.2
LISTEN_MIN = 8.0


@dataclass
class Found:
    host: str
    name: str = ""
    kind: str = "moonraker"
    model: str = "klipper"
    method: str = "lane_data"
    serial: str = ""
    supported: bool = True
    note: str = ""
    rank: int = 0  # which find wins for one address: 1 Flashforge UDP, 2 Moonraker, 3 the vendor's own port
    tags: List[str] = field(default_factory=list)


# --- local networks ----------------------------------------------------------

def local_ipv4() -> List[str]:
    ips: List[str] = []
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ips.append(s.getsockname()[0])
    except OSError:
        pass
    finally:
        s.close()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.append(info[4][0])
    except OSError:
        pass
    out = []
    for ip in ips:
        a = ipaddress.ip_address(ip)
        if a.is_private and not a.is_loopback and not a.is_link_local and ip not in out:
            out.append(ip)
    return out


def subnets(extra: Iterable[str] = ()) -> List[ipaddress.IPv4Network]:
    """This computer's /24s, plus the ones the user added (at most /22 each)."""
    nets: List[ipaddress.IPv4Network] = []
    for ip in local_ipv4():
        n = ipaddress.ip_network(ip + "/24", strict=False)
        if n not in nets:
            nets.append(n)
    for text in extra:
        n = ipaddress.ip_network(text.strip(), strict=False)
        if n.prefixlen < 22:
            raise ValueError(f"{text}: too big to sweep (at most /22)")
        if n not in nets:
            nets.append(n)
    return nets


# --- classifying a Moonraker printer (same rules as the Station) -----------

def classify_moonraker(objects: List[str], components: List[str]) -> Dict[str, Any]:
    names = set(objects)
    ff_nfc = bool(names & {"lanetag_klipper", "ff_nfc", "zmod_nfc"})
    flsun_nfc = "flsun_nfc" in names
    zmod = bool(names & {"zmod", "zmod_color", "zmod_ifs", "zmod_nfc"})
    kiln = "ifs_materials" in names
    ifs = "zmod_ifs" in names
    u1 = "print_task_config" in names
    mmu = "mmu" in names
    afc = "AFC" in names
    qidi = any(n.startswith("box_stepper slot") for n in names)
    extruders = sum(1 for n in names if n == "extruder" or (n.startswith("extruder") and n[8:9].isdigit()))
    spoollink = "spoollink" in components
    note = ""
    if zmod:
        model = "creator5" if extruders >= 4 else "ad5x" if ifs else "ad5m"
        method = "lane_data" if model == "ad5m" else "lanetag_klipper" if ff_nfc else "zmod_basic"
        label = {"creator5": "Creator 5", "ad5x": "AD5X", "ad5m": "AD5M"}[model]
        if not ff_nfc and model != "ad5m":
            note = "Zmod without the LaneTag for Klipper plugin: color and material only"
    elif kiln and ff_nfc:
        model, method, label = "ad5x", "lanetag_klipper", "AD5X"
    elif u1:
        model = "snapmaker_u1"
        method = "lanetag_klipper" if ff_nfc else "snapmaker" if spoollink else "snapmaker_stock"
        label = "U1"
    elif flsun_nfc:
        model, method, label = "klipper", "lanetag_klipper", "FLSUN T1"
    elif ff_nfc:
        # Any other Klipper printer with LaneTag for Klipper (the T1 since it
        # moved off FLSUN_NFC). Same rule as the Station's discovery.cpp.
        model, method, label = "klipper", "lanetag_klipper", "Klipper"
    elif qidi:
        model, method, label = "qidi", "qidi_box", "Qidi"
    else:
        model = "klipper"
        method = "happy_hare" if mmu else "afc" if afc else "lane_data"
        label = "Klipper"
    return {"model": model, "method": method, "label": label, "note": note}


def _host_order(f: "Found") -> tuple:
    try:
        return (0, ipaddress.ip_address(f.host).packed)
    except ValueError:
        return (1, f.host.encode())


class Discovery:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self.found: Dict[tuple, Found] = {}
        self.running = False
        self.progress = 0
        self.subnets: List[str] = []
        self.error = ""
        self._task: Optional[asyncio.Task] = None

    def snapshot(self) -> Dict[str, Any]:
        return {"running": self.running, "progress": self.progress, "subnets": self.subnets, "error": self.error,
                "found": [asdict(f) for f in sorted(self.found.values(), key=_host_order)]}

    def start(self, extra_subnets: Iterable[str] = ()) -> None:
        if self.running:
            return
        nets = subnets(extra_subnets)
        if not nets:
            raise ValueError("this computer isn't on a private network")
        self.found.clear()
        self.error = ""
        self.progress = 0
        self.subnets = [str(n) for n in nets]
        self.running = True
        self._task = asyncio.create_task(self._search(nets))

    def _add(self, f: Found) -> None:
        key = (f.host, f.kind if f.kind in ("spoolman", "station") else "printer")
        old = self.found.get(key)
        if old is None or f.rank > old.rank:
            if old is not None and not f.serial:
                f.serial = old.serial
            self.found[key] = f

    # --- UDP ---

    def _flashforge_reply(self, data: bytes, host: str) -> None:
        if len(data) < 0x92:
            return

        def text(b: bytes) -> str:
            return b.split(b"\0", 1)[0].decode("utf-8", "replace").strip()

        product = struct.unpack(">H", data[0x88:0x8A])[0]
        f = Found(host=host, rank=1, kind="flashforge", name=text(data[:128]) or "Flashforge",
                  serial=text(data[0x92:0x92 + 128]), model="ad5x", method="stock")
        if product in (0x28, 0x29):
            f.model = "creator5"
        elif product in (0x23, 0x24):
            f.model, f.method, f.supported = "ad5m", "lane_data", False
            f.note = "stock AD5M firmware has no filament slots to set; it needs Zmod or Forge-X"
        elif product != 0x26:
            f.model, f.supported = "flashforge", False
            f.note = f"this Flashforge printer (product 0x{product:x}) is not supported"
        if f.supported:
            f.note = "stock firmware: enter the printer's check code"
        self._add(f)

    def _bambu_reply(self, data: bytes, host: str) -> None:
        msg = data.decode("utf-8", "replace")
        if "bambulab" not in msg:
            return
        heads = {}
        for line in msg.splitlines():
            k, sep, v = line.partition(":")
            if sep:
                heads[k.strip().lower()] = v.strip()
        # The address the reply came from, never one the reply names: any
        # device can send this packet, and its "location" is just text.
        f = Found(host=host, rank=3, kind="bambu", model="bambu", method="bambu",
                  serial=heads.get("usn", ""))
        f.name = heads.get("devname.bambu.com") or "Bambu " + heads.get("devmodel.bambu.com", "")
        f.note = ("the printer is in cloud mode: turn on LAN Only mode, then enter its access code"
                  if heads.get("devconnect.bambu.com") == "cloud" else "enter the printer's LAN access code")
        self._add(f)

    def _udp_sockets(self, nets: List[ipaddress.IPv4Network]) -> List[socket.socket]:
        socks = []
        try:
            ff = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            ff.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            ff.bind(("", 0))
            ff.setblocking(False)
            for n in nets:
                for target in (("255.255.255.255", FF_DISCOVERY_PORT), (str(n.broadcast_address), FF_DISCOVERY_PORT),
                               FF_MULTICAST):
                    try:
                        ff.sendto(FF_REQUEST, target)
                    except OSError:
                        pass
            socks.append(("ff", ff))
        except OSError:
            pass
        try:
            bb = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            bb.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    bb.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            bb.bind(("", BAMBU_SSDP_PORT))
            mreq = struct.pack("4s4s", socket.inet_aton(BAMBU_GROUP), socket.inet_aton("0.0.0.0"))
            bb.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            bb.setblocking(False)
            socks.append(("bambu", bb))
        except OSError:
            pass  # another program (Bambu Studio, OrcaSlicer) may hold the port
        return socks

    def _poll_udp(self, socks) -> None:
        for kind, s in socks:
            while True:
                try:
                    data, (host, _) = s.recvfrom(2048)
                except (BlockingIOError, InterruptedError):
                    break
                except OSError:
                    break
                if kind == "ff":
                    self._flashforge_reply(data, host)
                else:
                    self._bambu_reply(data, host)

    # --- TCP ---

    async def _probe(self, host: str, port: int, timeout: float) -> str:
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
            w.close()
            return "open"
        except ConnectionRefusedError:
            return "closed"
        except (asyncio.TimeoutError, OSError):
            return "absent"

    async def _sweep(self, hosts: List[str], port: int, timeout: float, p0: int, p1: int, socks) -> Dict[str, str]:
        out: Dict[str, str] = {}
        sem = asyncio.Semaphore(PARALLEL)
        done = 0

        async def one(h: str) -> None:
            nonlocal done
            async with sem:
                out[h] = await self._probe(h, port, timeout)
            done += 1
            self.progress = p0 + (p1 - p0) * done // max(1, len(hosts))
            self._poll_udp(socks)

        await asyncio.gather(*(one(h) for h in hosts))
        return out

    # --- identifying ---

    async def _identify_moonraker(self, host: str) -> None:
        mr = Moonraker(self.session, host, MOONRAKER_PORT)
        try:
            objects = await mr.objects()
            info = await mr.info()
        except MoonrakerError as e:
            f = Found(host=host, rank=2, name="Moonraker", supported=False, tags=["needs_access"])
            f.note = ("Moonraker doesn't trust this computer yet: add the printer, then use Fix access"
                      if e.status in (401, 403) else
                      "Moonraker answers but would not list Klipper's objects (Klipper not ready?)")
            self._add(f)
            return
        c = classify_moonraker(objects, list((info or {}).get("components", [])))
        name, _ = await mr.ui_name()
        if not name:
            try:
                pinfo = await mr.result("GET", "/printer/info")
                hostname = (pinfo or {}).get("hostname", "")
            except MoonrakerError:
                hostname = ""
            name = hostname if c["model"] == "klipper" and hostname else c["label"]
        self._add(Found(host=host, rank=2, name=str(name), model=c["model"], method=c["method"], note=c["note"]))

    async def _identify_creality(self, host: str) -> None:
        try:
            r, w = await asyncio.wait_for(asyncio.open_connection(host, CREALITY_PORT), 2)
        except (asyncio.TimeoutError, OSError):
            return
        try:
            w.write((f"GET / HTTP/1.1\r\nHost: {host}:9999\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                     "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            seen = b""
            loop = asyncio.get_running_loop()
            end = loop.time() + 2.5
            while loop.time() < end and len(seen) < 4096:
                try:
                    chunk = await asyncio.wait_for(r.read(1024), max(0.05, end - loop.time()))
                except asyncio.TimeoutError:
                    break
                if not chunk:
                    break
                seen += chunk
                if b'"model"' in seen:
                    break
        finally:
            w.close()
        text = seen.decode("utf-8", "replace")
        if not text.startswith("HTTP/1.1 101"):
            return
        name = "Creality"
        at = text.find('"model"')
        if at >= 0:
            start = text.find('"', text.find(":", at) + 1) + 1
            end_q = text.find('"', start)
            if start > 0 and end_q > start:
                name = text[start:end_q]
        self._add(Found(host=host, rank=3, kind="creality", model="creality", method="creality_cfs", name=name))

    async def _get_json(self, url: str) -> Any:
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=3)) as r:
                if r.status != 200:
                    return None
                return await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError):
            return None

    async def _identify_anycubic(self, host: str) -> None:
        info = await self._get_json(f"http://{host}:{ANYCUBIC_PORT}/info")
        if not isinstance(info, dict) or not (isinstance(info.get("modelId"), str) or isinstance(info.get("token"), str)):
            return
        f = Found(host=host, rank=3, kind="anycubic", model="anycubic", method="anycubic_ace",
                  name=info.get("printerName") or info.get("modelName") or "Anycubic")
        if info.get("ctrlType") == "cloud":
            f.note = "the printer is in cloud mode: turn on LAN mode on its screen"
        self._add(f)

    async def _identify_spoolman(self, host: str) -> None:
        info = await self._get_json(f"http://{host}:{SPOOLMAN_PORT}/api/v1/info")
        if not isinstance(info, dict) or not isinstance(info.get("version"), str):
            return
        self._add(Found(host=host, rank=3, kind="spoolman", model="spoolman", method="spoolman", name="Spoolman",
                        note=f"Spoolman {info['version']}"))

    async def _identify_station(self, host: str) -> None:
        """A LaneTag Station Wi-Fi: GET /api/status names it. One with a page
        password only says 401 (as many other devices do): add those by hand."""
        info = await self._get_json(f"http://{host}:{STATION_PORT}/api/status")
        if not isinstance(info, dict) or not str(info.get("product") or "").startswith("LaneTag") \
                or not info.get("device"):
            return
        note = " ".join(str(x) for x in (info.get("product"), info.get("version")) if x)
        if info.get("board"):
            note += f" · {info['board']}"
        self._add(Found(host=host, rank=3, kind="station", model="station", method="station",
                        name=str(info["device"]), note=note))

    # --- the search ---

    async def _search(self, nets: List[ipaddress.IPv4Network]) -> None:
        socks = self._udp_sockets(nets)
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            me = set(local_ipv4())
            hosts = [str(h) for n in nets for h in n.hosts() if str(h) not in me]
            seen = await self._sweep(hosts, MOONRAKER_PORT, CONNECT_TIMEOUT, 0, 30, socks)
            silent = [h for h in hosts if seen[h] == "absent"]
            retry = await self._sweep(silent, MOONRAKER_PORT, RETRY_TIMEOUT, 30, 70, socks)
            seen.update(retry)
            await asyncio.gather(*(self._identify_moonraker(h) for h in hosts if seen[h] == "open"))
            alive = [h for h in hosts if seen[h] != "absent"]
            self.progress = 75
            cr = await self._sweep(alive, CREALITY_PORT, RETRY_TIMEOUT, 75, 82, socks)
            ac = await self._sweep(alive, ANYCUBIC_PORT, RETRY_TIMEOUT, 82, 89, socks)
            sp = await self._sweep(alive, SPOOLMAN_PORT, RETRY_TIMEOUT, 89, 93, socks)
            ws = await self._sweep(alive, STATION_PORT, RETRY_TIMEOUT, 93, 96, socks)
            jobs = []
            for h in alive:
                if cr[h] == "open":
                    jobs.append(self._identify_creality(h))
                if ac[h] == "open":
                    jobs.append(self._identify_anycubic(h))
                if sp[h] == "open":
                    jobs.append(self._identify_spoolman(h))
                if ws[h] == "open":
                    jobs.append(self._identify_station(h))
            await asyncio.gather(*jobs)
            while loop.time() - started < LISTEN_MIN:
                self._poll_udp(socks)
                await asyncio.sleep(0.1)
            self._poll_udp(socks)
        except Exception as e:  # a failed search must not leave "running" stuck
            self.error = f"{e.__class__.__name__}: {e}"
        finally:
            for _, s in socks:
                s.close()
            self.progress = 100
            self.running = False
