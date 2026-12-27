"""Link's web page and JSON API."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from importlib import resources
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode

import aiohttp
from aiohttp import web
from yarl import URL

from . import __version__, access, readers
from .discovery import Discovery
from .moonraker import Moonraker, MoonrakerError
from .scans import PrinterPlugin, ScanHub
from . import proxyguard as pg
from . import spoolman as sm
from . import stations as st
from .pairing import GRANTS, Pairing, write_grant
from .security import CORS_ORIGIN, PAGE, add_cors, make_middleware
from .store import Store

STORE = web.AppKey("store", Store)
SESSION = web.AppKey("session", aiohttp.ClientSession)
DISCOVERY = web.AppKey("discovery", Discovery)
READER = web.AppKey("reader", readers.ReaderService)
SCALE = web.AppKey("scale", readers.ReaderService)
PAIRING = web.AppKey("pairing", Pairing)
EMBEDDED = web.AppKey("embedded", bool)

# The proxy: Moonraker reads a paired page (Pegboard) may make through Link,
# for printers on Link's list only. GET only; nothing that changes a printer.
PROXY_PATHS = {
    "printer/objects/query", "printer/objects/list", "printer/info", "server/info",
    "server/database/item", "server/webcams/list", "server/gcode_store", "server/files/list",
    "server/files/directory", "server/files/metadata", "server/history/list", "server/spoolman/spool_id",
    "machine/update/status", "machine/system_info", "server/config", "server/files/roots",
    "server/paxx_settings/list", "server/paxx_settings/updates", "server/deltakit/list", "server/flsun_plugins/list",
    "server/hydrakit/list",
}
# Reads of files in the printer's config folder (HelixScreen settings, plugin
# configs): the same any device on the printer's network can read from
# Moonraker. Passed on as they are, not only JSON.
PROXY_PREFIXES = ("server/files/config/",)
# Database namespaces the proxy reads: the web UIs' names and settings, lane
# data, and the tools' own. Others may hold things a web page shouldn't see.
PROXY_NAMESPACES = {"fluidd", "mainsail", "lane_data", "helix-screen", "helix_plugin_manager", "lanetag_klipper",
                    "lanetag_pa"}
# Database namespaces a paired page may write through Link (with the "files"
# grant): the tools' own bookkeeping (Printer Plugins Manager, HelixScreen's
# home layout).
WRITE_NAMESPACES = {"helix_plugin_manager", "helix-screen"}
SCANS = web.AppKey("scans", ScanHub)


def _err(status: int, msg: str) -> web.Response:
    return web.json_response({"error": msg}, status=status)


async def _body(request: web.Request) -> Dict[str, Any]:
    try:
        data = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="not JSON")
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="expected a JSON object")
    return data


def _printer(request: web.Request) -> Dict[str, Any]:
    try:
        return request.app[STORE].printer(request.match_info["pid"])
    except KeyError:
        raise web.HTTPNotFound(text="no such printer")


def _clean_origin(o: str) -> str:
    o = o.strip().rstrip("/")
    if not (o.startswith("http://") or o.startswith("https://")) or "/" in o.split("://", 1)[1]:
        raise ValueError(f"{o}: a web page origin looks like https://example.com (no path)")
    if "*" in o:
        raise ValueError(f"{o}: wildcards are not allowed")
    return o


# --- handlers ---------------------------------------------------------------

async def index(request: web.Request) -> web.Response:
    page = resources.files("lanetag_link").joinpath("static/index.html").read_text(encoding="utf-8")
    # Only paired web pages (Pegboard's LaneTag tab) and the server Link runs
    # in may show Link's page in a frame; nothing else can (clickjacking).
    paired = {p["origin"] for p in request.app[STORE].config.get("paired", [])}
    ancestors = " ".join(["'self'"] + sorted(o for o in paired if " " not in o and ";" not in o))
    return web.Response(text=page, content_type="text/html",
                        headers={"Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                                            f"script-src 'self'; frame-ancestors {ancestors}",
                                 "Cache-Control": "no-cache"})


async def app_js(request: web.Request) -> web.Response:
    js = resources.files("lanetag_link").joinpath("static/app.js").read_text(encoding="utf-8")
    return web.Response(text=js, content_type="application/javascript", headers={"Cache-Control": "no-cache"})


async def status(request: web.Request) -> web.Response:
    store = request.app[STORE]
    if request.get(PAGE):
        # A paired page: what Link is, nothing about this computer.
        # Also what it does, so the page can say so: built into PrintWarden,
        # its own readers on or off, how many Stations it runs.
        return web.json_response({"product": "LaneTag Link", "version": __version__,
                                  "page": request[PAGE]["name"], "embedded": request.app.get(EMBEDDED, False),
                                  "readers": readers_on(request.app), "stations": len(_stations(request.app))})
    return web.json_response({"product": "LaneTag Link", "version": __version__, "settings_folder": str(store.folder),
                              "port": store.config["port"], "origins": store.config["origins"],
                              "subnets": store.config["subnets"], "pages": store.config["pages"],
                              "link_ip": store.config.get("link_ip", ""), "embedded": request.app.get(EMBEDDED, False),
                              "readers": readers_on(request.app), "stations": len(_stations(request.app))})


async def settings(request: web.Request) -> web.Response:
    store = request.app[STORE]
    data = await _body(request)
    try:
        if "origins" in data:
            store.config["origins"] = [_clean_origin(o) for o in data["origins"] if str(o).strip()]
        if "pages" in data:
            store.config["pages"] = [_clean_origin(o) for o in data["pages"] if str(o).strip()]
        if "readers" in data:
            on = bool(data["readers"])
            store.config["readers"] = on
            app = request.app
            if on:
                await _open_saved_ports(app)
            else:
                await asyncio.to_thread(app[READER].close)
                await asyncio.to_thread(app[SCALE].close)
        if "link_ip" in data:
            ip = str(data["link_ip"] or "").strip()
            if ip:
                ipaddress.ip_address(ip)  # ValueError: not an address
            store.config["link_ip"] = ip
        if "subnets" in data:
            nets = []
            for s in data["subnets"]:
                if str(s).strip():
                    n = ipaddress.ip_network(str(s).strip(), strict=False)
                    if n.prefixlen < 22 or not n.is_private:
                        raise ValueError(f"{s}: use a private network of /22 or smaller")
                    nets.append(str(n))
            store.config["subnets"] = nets
    except ValueError as e:
        return _err(400, str(e))
    store.save()
    return await status(request)


async def printers(request: web.Request) -> web.Response:
    store = request.app[STORE]
    return web.json_response({"printers": [store.public_printer(p) for p in store.printers]})


async def save_printer(request: web.Request) -> web.Response:
    store = request.app[STORE]
    data = await _body(request)
    try:
        p = store.upsert_printer(data)
    except KeyError:
        return _err(404, "no such printer")
    except ValueError as e:
        return _err(400, str(e))
    return web.json_response({"printer": store.public_printer(p)})


async def delete_printer(request: web.Request) -> web.Response:
    p = _printer(request)
    request.app[STORE].remove_printer(p["id"])
    return web.json_response({"ok": True})


async def forget_host_key(request: web.Request) -> web.Response:
    p = _printer(request)
    request.app[STORE].set_host_key(p["id"], "")
    return web.json_response({"ok": True})


async def check_access(request: web.Request) -> web.Response:
    p = _printer(request)
    store = request.app[STORE]
    out = await access.check(request.app[SESSION], store, p)
    # Only a Moonraker that let Link in says what the UI name is now; an
    # empty one there means the owner cleared it in Fluidd and Mainsail.
    if out.get("can_manage"):
        store.set_ui_name(p["id"], out["ui_name"], out["ui_name_from"])
    out["printer"] = store.public_printer(store.printer(p["id"]))
    return web.json_response(out)


async def plan_access(request: web.Request) -> web.Response:
    p = _printer(request)
    data = await _body(request)
    try:
        return web.json_response(await access.plan(request.app[SESSION], request.app[STORE], p,
                                                   data.get("route", "auto")))
    except access.AccessError as e:
        return _err(409, str(e))


async def apply_access(request: web.Request) -> web.Response:
    p = _printer(request)
    data = await _body(request)
    try:
        return web.json_response(await access.apply(request.app[SESSION], request.app[STORE], p,
                                                    data.get("route", "auto"), data.get("diff"),
                                                    bool(data.get("force"))))
    except access.AccessError as e:
        return _err(409, str(e))


async def discover_start(request: web.Request) -> web.Response:
    d = request.app[DISCOVERY]
    try:
        d.start(request.app[STORE].config["subnets"])
    except ValueError as e:
        return _err(400, str(e))
    return web.json_response(d.snapshot())


async def discover_status(request: web.Request) -> web.Response:
    return web.json_response(request.app[DISCOVERY].snapshot())


# --- reader and scans --------------------------------------------------------

def _plugin(app: web.Application, pid: str) -> PrinterPlugin:
    p = app[STORE].printer(pid)  # KeyError when it is gone
    mr = Moonraker(app[SESSION], p["host"], int(p.get("moonraker_port") or 7125),
                   app[STORE].secret(p["id"], "api_key"))
    return PrinterPlugin(mr)


async def reader_status(request: web.Request) -> web.Response:
    store = request.app[STORE]
    ports = await asyncio.to_thread(readers.list_serial_ports)
    return web.json_response({"ports": ports, "reader": request.app[READER].snapshot(),
                              "scale_reader": request.app[SCALE].snapshot(),
                              "weigh": request.app[SCANS].scale_summary(),
                              "saved": store.config["reader"], "scale_saved": store.config["scale"],
                              "target": store.config["target"]})


def readers_on(app: web.Application) -> bool:
    """Tag readers and a scale on this computer? Off: headless (a server
    without them, such as PrintWarden's container): no ports are opened and
    the page hides the Scan tab and the reader settings. Default: on, except
    inside another server."""
    v = app[STORE].config.get("readers")
    return (not app.get(EMBEDDED, False)) if v is None else bool(v)


async def _open_saved_ports(app: web.Application) -> None:
    store = app[STORE]
    ports = await asyncio.to_thread(readers.list_serial_ports)
    for key, svc in (("reader", app[READER]), ("scale", app[SCALE])):
        path = readers.match_port(store.config[key], ports)
        if path and path != app[READER].path:
            svc.open(path)


def _port_info(port: Dict[str, Any]) -> Dict[str, Any]:
    return {k: port[k] for k in ("path", "vid", "pid", "serial", "product")}


async def _open_port(request: web.Request, key: str, service: readers.ReaderService,
                     other: readers.ReaderService) -> web.Response:
    """{"path": "..."} opens that port and keeps it; {"path": ""} closes and forgets."""
    store = request.app[STORE]
    data = await _body(request)
    path = str(data.get("path") or "")
    if path and not readers_on(request.app):
        return _err(409, "tag readers are off here: turn them on under Settings first")
    if not path:
        await asyncio.to_thread(service.close)
        store.config[key] = {}
    else:
        if path == other.path:
            return _err(409, f"{path} is already open as the " + ("scale" if key == "reader" else "tag reader")
                        + ("" if key == "reader" else "; a Bridge's own scale is read with its tags"))
        ports = await asyncio.to_thread(readers.list_serial_ports)
        port = next((p for p in ports if p["path"] == path), None)
        if port is None:
            return _err(404, f"{path} is not a USB serial port on this computer")
        await asyncio.to_thread(service.open, path)
        store.config[key] = _port_info(port)
    store.save()
    request.app[SCANS].on_scale(_scale_status(request.app))
    return await reader_status(request)


def _scale_status(app: web.Application) -> Optional[Dict[str, Any]]:
    """The scale whose weights count: the scale port's Bridge when one is
    open, else the tag reader's own (a Bridge with a scale)."""
    if app[SCALE].state != "closed":
        return app[SCALE].scale
    return app[READER].scale


def _scale_service(app: web.Application) -> readers.ReaderService:
    return app[SCALE] if app[SCALE].state != "closed" else app[READER]


async def reader_open(request: web.Request) -> web.Response:
    return await _open_port(request, "reader", request.app[READER], request.app[SCALE])


async def scale_open(request: web.Request) -> web.Response:
    """A second LaneTag Bridge, for its scale only."""
    return await _open_port(request, "scale", request.app[SCALE], request.app[READER])


async def reader_find(request: web.Request) -> web.Response:
    """Probe the likely ports for a PN532 or LaneTag Bridge and open the first."""
    if not readers_on(request.app):
        return _err(409, "tag readers are off here: turn them on under Settings first")
    service = request.app[READER]
    await asyncio.to_thread(service.close)
    ports = [p for p in await asyncio.to_thread(readers.list_serial_ports) if p["path"] != request.app[SCALE].path]
    found = await asyncio.to_thread(readers.find_reader, ports)
    if found is None:
        return _err(404, "no PN532 or LaneTag Bridge answered on this computer's USB serial ports")
    store = request.app[STORE]
    await asyncio.to_thread(service.open, found["path"])
    store.config["reader"] = _port_info(found)
    store.save()
    return await reader_status(request)


async def reader_scale(request: web.Request) -> web.Response:
    """{"tare": true} or {"calibrate": grams} on the Bridge's scale."""
    data = await _body(request)
    if data.get("tare"):
        command = {"tare": True}
    elif isinstance(data.get("calibrate"), (int, float)) and data["calibrate"] > 0:
        command = {"calibrate": data["calibrate"]}
    else:
        return _err(400, "send {\"tare\": true} or {\"calibrate\": grams}")
    why = await _scale_service(request.app).scale_command(command)
    if why:
        return _err(409, why)
    return web.json_response({"ok": True})


async def weigh(request: web.Request) -> web.Response:
    """Send the weight on the pan for a scan's spool now."""
    try:
        entry = await request.app[SCANS].weigh(int(request.match_info["sid"]))
    except LookupError as e:
        return _err(404, str(e))
    except ValueError as e:
        return _err(409, str(e))
    return web.json_response({"scan": entry})


async def undo_weight(request: web.Request) -> web.Response:
    try:
        entry = await request.app[SCANS].undo_weight(int(request.match_info["sid"]))
    except LookupError as e:
        return _err(404, str(e))
    except ValueError as e:
        return _err(409, str(e))
    return web.json_response({"scan": entry})


async def resend(request: web.Request) -> web.Response:
    try:
        entry = await request.app[SCANS].resend(int(request.match_info["sid"]))
    except LookupError as e:
        return _err(404, str(e))
    except ValueError as e:
        return _err(409, str(e))
    return web.json_response({"scan": entry})


# --- a phone as the reader (Pegboard Online on Android, Web NFC) -------------------

async def phone_scan(request: web.Request) -> web.Response:
    """A tag a phone read in Pegboard: {"serial", "records"} (Web NFC's NDEF
    records, data base64). It goes the way a USB reader's scan goes."""
    from . import phone
    try:
        tag = phone.phone_tag(await _body(request))
    except phone.PhoneError as e:
        return _err(400, str(e))
    entry = request.app[SCANS].on_tag(tag, phone.READER)
    return web.json_response(entry)


async def phone_tag_for_spool(request: web.Request) -> web.Response:
    """The records a phone writes for Spoolman spool {sid} (OpenSpool, sized
    for ?capacity= bytes of the tag)."""
    from . import phone
    hub = request.app[SCANS]
    if hub.spoolman is None:
        return _err(409, "set Spoolman on Link's page first")
    try:
        sid = int(request.match_info["sid"])
        cap = int(request.query.get("capacity") or phone.CAPACITY_DEFAULT)
    except ValueError:
        return _err(400, "spool and capacity must be numbers")
    try:
        spool = await hub.spoolman.get_spool(sid)
        return web.json_response(phone.spool_records(spool, cap))
    except phone.PhoneError as e:
        return _err(400, str(e))
    except Exception as e:  # Spoolman down or no such spool
        return _err(502, f"Spoolman: {e}")


async def rescan(request: web.Request) -> web.Response:
    service = request.app[READER]
    if service.state != "connected":
        return _err(409, "no reader is open")
    service.forget()
    return web.json_response({"ok": True})


# --- pairing (web pages such as Pegboard) ------------------------------------------

async def pair_request(request: web.Request) -> web.Response:
    """From the asking page: {"name": "Pegboard"} -> {"id", "code"}."""
    origin = request.headers.get("Origin")
    if not origin or not request.get(CORS_ORIGIN):
        return _err(400, "pairing is for other web pages; Link's own page needs none")
    data = await _body(request)
    try:
        r = request.app[PAIRING].request(origin, data.get("name", ""))
    except ValueError as e:
        return _err(429, str(e))
    return web.json_response(r)


async def pair_poll(request: web.Request) -> web.Response:
    """From the asking page: pending, allowed (with the token, once), denied or expired."""
    return web.json_response(request.app[PAIRING].poll(request.match_info["rid"], request.headers.get("Origin", "")))


async def pages_list(request: web.Request) -> web.Response:
    pg = request.app[PAIRING]
    return web.json_response({"allowed": request.app[STORE].config["pages"], "waiting": pg.waiting(),
                              "paired": pg.paired(), "grants": GRANTS})


async def pages_answer(request: web.Request) -> web.Response:
    data = await _body(request)
    try:
        request.app[PAIRING].answer(request.match_info["rid"], bool(data.get("allow")))
    except KeyError:
        return _err(404, "that request is gone (it waits 5 minutes)")
    return await pages_list(request)


async def pages_grants(request: web.Request) -> web.Response:
    data = await _body(request)
    try:
        request.app[PAIRING].set_grants(request.match_info["page"], list(data.get("grants") or []))
    except KeyError:
        return _err(404, "no such page")
    return await pages_list(request)


async def pages_remove(request: web.Request) -> web.Response:
    try:
        request.app[PAIRING].remove(request.match_info["page"])
    except KeyError:
        return _err(404, "no such page")
    return await pages_list(request)


def _proxy_allowed(path: str, query: Dict[str, str]) -> Optional[str]:
    """None when Link passes this read on, else why not (path already checked)."""
    if path not in PROXY_PATHS and not path.startswith(PROXY_PREFIXES):
        return f"Link doesn't pass {path} on (paired pages get a fixed set of reads)"
    if path == "server/database/item" and query.get("namespace") not in PROXY_NAMESPACES:
        return "Link doesn't pass that database namespace on"
    return None


async def _proxy_to(request: web.Request, p: Dict[str, Any], path: str) -> web.StreamResponse:
    """A request to the printer's Moonraker, answered as Moonraker answered it.
    GET: the allowed reads. POST/DELETE: the changes in pairing.WRITE_RULES,
    only with the grant the page has on Link's page."""
    path = path.strip("/")
    why = pg.check_path(path)
    query, why_q = pg.checked_query(request)
    if why or why_q:
        return _err(403, why or why_q)
    write = request.method != "GET"
    if write:
        grant = write_grant(request.method, path)
        page = request.get(PAGE)
        if grant is None or page is None:
            return _err(403, f"Link doesn't pass {request.method} {path} on")
        if grant not in page.get("grants", []):
            return _err(403, f"{page['name']} may not {GRANTS[grant][0].lower() + GRANTS[grant][1:]} through LaneTag Link "
                             "yet: allow it on LaneTag Link's page, Settings > Web pages that use Link")
    else:
        why = _proxy_allowed(path, query)
        if why:
            return _err(403, why)
        # Config files can hold secrets (power devices, MQTT, notifier URLs):
        # reading them takes the "files" grant, except HelixScreen's own folder
        # (layouts, plugin manifests and icons).
        page = request.get(PAGE)
        secret_read = path == "server/config" or (path.startswith("server/files/config/") and
                                                  not path.startswith("server/files/config/helixscreen/"))
        if secret_read and page is not None and "files" not in page.get("grants", []):
            return _err(403, f"{page['name']} may not read the printer's config files through LaneTag Link yet: "
                             "allow \"Change files on printers\" for it on LaneTag Link's page")
    url, why = pg.build_url("http", p["host"], int(p.get("moonraker_port") or 7125), path, query)
    if why:
        return _err(403, why)
    key = request.app[STORE].secret(p["id"], "api_key")
    headers = {"X-Api-Key": key} if key else {}
    kw: Dict[str, Any] = {}
    if write:
        if request.headers.get("Content-Type"):
            headers["Content-Type"] = request.headers["Content-Type"]
        if path == "server/database/item":
            # A small JSON body: only the tools' own namespaces.
            if request.content_type != "application/json":
                return _err(415, "send the database item as JSON")
            try:
                item = json.loads(await request.read() or b"{}")
                assert isinstance(item, dict)
            except (ValueError, AssertionError):
                return _err(400, "send the database item as a JSON object")
            # The body's and the query's namespace (Moonraker reads both) must agree.
            names = {n for n in (item.get("namespace"), query.get("namespace")) if n}
            ns = names.pop() if len(names) == 1 else None
            if ns not in WRITE_NAMESPACES:
                return _err(403, "Link doesn't pass writes to that database namespace on")
            # Link's own copy goes out: JSON, with the checked namespace.
            item["namespace"] = ns
            headers["Content-Type"] = "application/json"
            kw["data"] = json.dumps(item).encode()
        else:
            kw["data"] = request.content  # streamed: uploads are not limited to client_max_size
    try:
        async with request.app[SESSION].request(request.method, url, headers=headers, **kw,
                                                timeout=aiohttp.ClientTimeout(total=300 if write else 15,
                                                                              connect=3)) as r:
            body = await pg.read_limited(r)
            if body is None:
                return _err(502, "the printer's answer is too large to pass on")
            return pg.safe_response(r, body)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        return _err(502, f"no answer from {p['host']}: {e.__class__.__name__}")


async def proxy(request: web.Request) -> web.StreamResponse:
    """GET /api/printers/{pid}/moonraker/{path}?...: a read from the printer's
    Moonraker, for a paired page. Only allowed reads, only printers on the list."""
    p = _printer(request)
    if p.get("pending"):
        return _err(403, "that printer was shared by a web page and isn't approved on LaneTag Link's page yet")
    return await _proxy_to(request, p, request.match_info["path"])


def _known_spoolman(app: web.Application, host: str, port: int) -> Optional[str]:
    """The Spoolman at host:port, if Link knows it: its own (Printers >
    Spoolman) or one a paired page shared (Pegboard's)."""
    from urllib.parse import urlsplit
    store = app[STORE]
    for url in [store.config["spoolman"].get("url", "")] + store.config.get("spoolman_shared", []):
        if not url:
            continue
        u = urlsplit(url)
        if (u.hostname or "").lower() == host and (u.port or 7912) == port:
            return url.rstrip("/")
    return None


async def _spoolman_to(request: web.Request, base: str, path: str) -> web.StreamResponse:
    """A request to Spoolman's API (api/v1/...), answered as Spoolman answered.
    Reads pass; changes only with the page's "spoolman" grant."""
    why = pg.check_path(path)
    query, why_q = pg.checked_query(request)
    if why or why_q or not path.startswith("api/v1/"):
        return _err(403, why or why_q or "only Spoolman's api/v1 is passed on")
    page = request.get(PAGE)
    if request.method != "GET":
        if page is None:
            return _err(403, f"Link doesn't pass {request.method} {path} on")
        if "spoolman" not in page.get("grants", []):
            return _err(403, f"{page['name']} may not change spools and filaments in Spoolman through LaneTag Link "
                             "yet: allow it on LaneTag Link's page, Settings > Web pages that use Link")
    b = URL(base)
    url, why = pg.build_url(b.scheme, b.host, b.port, path, query)
    if why:
        return _err(403, why)
    headers: Dict[str, str] = {}
    kw: Dict[str, Any] = {}
    if request.method != "GET":
        if request.headers.get("Content-Type"):
            headers["Content-Type"] = request.headers["Content-Type"]
        kw["data"] = request.content
    try:
        async with request.app[SESSION].request(request.method, url, headers=headers, **kw,
                                                timeout=aiohttp.ClientTimeout(total=60, connect=3)) as r:
            body = await pg.read_limited(r)
            if body is None:
                return _err(502, "Spoolman's answer is too large to pass on")
            return pg.safe_response(r, body)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        return _err(502, f"no answer from Spoolman at {base}: {e.__class__.__name__}")


async def proxy_via(request: web.Request) -> web.StreamResponse:
    """GET/POST/DELETE /api/via/{host}/{port}/{path}: the same, by the printer's address,
    for tools that know printers by their Moonraker URL. The printer must be
    on Link's list (Pegboard shares its list: /api/printers/share)."""
    host, port = request.match_info["host"].lower(), int(request.match_info["port"])
    path = request.match_info["path"].strip("/")
    if path.startswith("api/v1/"):
        base = _known_spoolman(request.app, host, port)
        if base is None:
            return _err(404, f"{host}:{port} is not a Spoolman LaneTag Link knows (Pegboard shares its own)")
        return await _spoolman_to(request, base, path)
    for p in request.app[STORE].printers:
        if p.get("host", "").lower() == host and int(p.get("moonraker_port") or 7125) == port and not p.get("pending"):
            return await _proxy_to(request, p, request.match_info["path"])
    return _err(404, f"{host}:{port} is not on LaneTag Link's printer list")


async def share_printers(request: web.Request) -> web.Response:
    """POST /api/printers/share {"printers": [{name, url}]}: a paired page's
    printers (Pegboard's list), added to Link's by address only: never SSH,
    keys or anything else, and nothing is removed or renamed."""
    from urllib.parse import urlsplit
    store = request.app[STORE]
    data = await _body(request)
    page = request.get(PAGE)  # None: Link's own page (PrintWarden's Pegboard), no approval needed
    have = {(p.get("host", "").lower(), int(p.get("moonraker_port") or 7125)) for p in store.printers}
    added, refused = [], []
    for item in (data.get("printers") or [])[:100]:
        try:
            u = urlsplit(str(item.get("url") or ""))
            host, port = (u.hostname or "").lower(), u.port or 7125
        except ValueError:
            continue
        if u.scheme != "http" or not host or (host, port) in have:
            continue
        if page is not None and not lan_host(host):
            refused.append(host)
            continue
        if page is not None and sum(1 for x in store.printers if x.get("pending")) >= MAX_PENDING:
            refused.append(host)  # approve or ignore the waiting ones first
            continue
        # From another web page: waits for approval on Link's page before Link
        # talks to it for a page.
        p = store.upsert_printer({"name": str(item.get("name") or host)[:60], "host": host,
                                  "moonraker_port": port, "kind": "moonraker", "pending": page is not None,
                                  "shared_by": page["name"] if page else ""})
        have.add((host, port))
        added.append(store.public_printer(p))
    # Pegboard's Spoolman ("workshop.spoolman"), so the tools reach it through Link too.
    sm_url = str(data.get("spoolman") or "").strip()
    if sm_url:
        try:
            sm_url = sm.clean_url(sm_url)
        except sm.SpoolmanError:
            sm_url = ""
    if sm_url and page is not None and not lan_host(URL(sm_url).host or ""):
        refused.append(sm_url)
        sm_url = ""
    known = store.config.setdefault("spoolman_shared", []) + [store.config["spoolman"].get("url", "")]
    pending = store.config.setdefault("spoolman_pending", [])
    if sm_url and sm_url not in known and sm_url not in pending:
        if page is None:
            store.config["spoolman_shared"] = (store.config["spoolman_shared"] + [sm_url])[-4:]
        else:
            store.config["spoolman_pending"] = (pending + [sm_url])[-4:]
        store.save()
    if added or sm_url:
        request.app[SCANS].publish("pending", {})
    return web.json_response({"added": added, "spoolman": sm_url, "refused": refused,
                              "note": "shared printers and Spoolman wait for approval on LaneTag Link's page"})


MAX_PENDING = 20  # shared printers waiting for approval, at most


def lan_host(host: str) -> bool:
    """A printer or Spoolman a web page may share: a private LAN address (not
    loopback or link-local), or a .local / single-label host name."""
    host = host.strip("[]").lower()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # A name with a letter in it: all-digit or 0x... names are addresses in
        # disguise (2130706433 and 0x7f000001 are 127.0.0.1).
        return (bool(re.fullmatch(r"[a-z0-9-]+(\.local)?", host)) and host != "localhost"
                and bool(re.search(r"[a-z]", host.split(".")[0])) and not re.fullmatch(r"0x[0-9a-f]+(\.local)?", host))
    return ip.is_private and not (ip.is_loopback or ip.is_link_local or ip.is_unspecified)


async def approve_printer(request: web.Request) -> web.Response:
    """Link's page: use a printer a web page shared (Remove ignores it)."""
    p = _printer(request)
    p["pending"] = False
    request.app[STORE].save()
    return web.json_response({"printer": request.app[STORE].public_printer(p)})


async def spoolman_pending(request: web.Request) -> web.Response:
    """Link's page: {"url": ..., "approve": true|false} for a shared Spoolman."""
    store = request.app[STORE]
    data = await _body(request)
    url = str(data.get("url") or "")
    if url not in store.config.get("spoolman_pending", []):
        return _err(404, "no such shared Spoolman")
    store.config["spoolman_pending"].remove(url)
    if data.get("approve"):
        store.config["spoolman_shared"] = (store.config.get("spoolman_shared", []) + [url])[-4:]
    store.save()
    return web.json_response({"pending": store.config["spoolman_pending"], "shared": store.config["spoolman_shared"]})


# --- LaneTag Stations -----------------------------------------------------------

def _stations(app: web.Application) -> list:
    return app[STORE].config.setdefault("stations", [])


def _station(request: web.Request) -> Tuple[Dict[str, Any], st.Station]:
    sid = request.match_info["sid"]
    for s_ in _stations(request.app):
        if s_["id"] == sid:
            pw = request.app[STORE].secrets.get("station:" + sid, {}).get("password", "")
            return s_, st.Station(request.app[SESSION], s_["host"], pw)
    raise web.HTTPNotFound(text="no such Station")


def _public_station(app: web.Application, s_: Dict[str, Any]) -> Dict[str, Any]:
    return {**s_, "password_set": bool(app[STORE].secrets.get("station:" + s_["id"], {}).get("password"))}


async def stations_list(request: web.Request) -> web.Response:
    return web.json_response({"stations": [_public_station(request.app, s_) for s_ in _stations(request.app)]})


async def station_save(request: web.Request) -> web.Response:
    """{id?, name, host, password?}: add or change a Station; it must answer as one."""
    store = request.app[STORE]
    data = await _body(request)
    try:
        host = st.clean_host(data.get("host"))
    except ValueError as e:
        return _err(400, str(e))
    sid = str(data.get("id") or "")
    old = next((s_ for s_ in _stations(request.app) if s_["id"] == sid), None) if sid else None
    if sid and old is None:
        return _err(404, "no such Station")
    pw = data.get("password")
    # A saved password never follows a Station to another address.
    moved = old is not None and old["host"] != host
    if moved and pw is None:
        pw = ""
    password = (pw if pw is not None else
                store.secrets.get("station:" + sid, {}).get("password", "") if sid else "")
    try:
        status = await st.Station(request.app[SESSION], host, password or "").status()
    except st.StationError as e:
        return _err(409, str(e))
    import uuid
    s_ = old or {"id": uuid.uuid4().hex[:8]}
    s_.update(host=host, name=str(data.get("name") or "").strip()[:60] or status.get("device") or host)
    if old is None:
        _stations(request.app).append(s_)
    sec = store.secrets.setdefault("station:" + s_["id"], {})
    if pw is not None:
        if pw:
            sec["password"] = str(pw)
        else:
            sec.pop("password", None)
    if not sec:
        store.secrets.pop("station:" + s_["id"], None)
    store.save()
    return web.json_response({"station": _public_station(request.app, s_), "status": status})


async def station_delete(request: web.Request) -> web.Response:
    s_, _ = _station(request)
    store = request.app[STORE]
    store.config["stations"] = [x for x in _stations(request.app) if x["id"] != s_["id"]]
    store.secrets.pop("station:" + s_["id"], None)
    store.save()
    return web.json_response({"ok": True})


async def station_status(request: web.Request) -> web.Response:
    _, client = _station(request)
    try:
        return web.json_response(await client.status())
    except st.StationError as e:
        return _err(e.status, str(e))


async def station_slots(request: web.Request) -> web.Response:
    _, client = _station(request)
    q = {"printer": request.query["printer"]} if request.query.get("printer", "").isdigit() else None
    try:
        code, data = await client.call("GET", "/api/slots", query=q)
    except st.StationError as e:
        return _err(e.status, str(e))
    return web.json_response(data if data is not None else {"ok": False, "error": f"HTTP {code}"}, status=code)


async def station_action(request: web.Request) -> web.Response:
    """POST /api/stations/{sid}/{action}: a Scan-tab button, passed on as is."""
    _, client = _station(request)
    action = request.match_info["action"]
    body = await _body(request)
    why = st.check_action(action, body)
    if why:
        return _err(403, why)
    try:
        code, data = await client.call("POST", "/api/" + action, body)
    except st.StationError as e:
        return _err(e.status, str(e))
    return web.json_response(data if data is not None else {"ok": code == 200}, status=code)


# --- Spoolman -------------------------------------------------------------------

def _spoolman_view(app: web.Application) -> Dict[str, Any]:
    store = app[STORE]
    return {"url": store.config["spoolman"].get("url", ""), "scale": store.config["scale_send"],
            "shared": store.config.get("spoolman_shared", []), "pending": store.config.get("spoolman_pending", [])}


async def spoolman_get(request: web.Request) -> web.Response:
    return web.json_response(_spoolman_view(request.app))


async def spoolman_candidates(request: web.Request) -> web.Response:
    """Spoolman addresses the printers use, and Spoolman servers discovery found."""
    store = request.app[STORE]
    found = request.app[DISCOVERY].snapshot().get("found") or []
    c = await sm.candidates(request.app[SESSION], store.printers, found,
                            lambda pid: store.secret(pid, "api_key"))
    return web.json_response({"candidates": c, **_spoolman_view(request.app)})


async def spoolman_set(request: web.Request) -> web.Response:
    """{"url": ...} (checked against Spoolman, "" for none) and/or scale
    options {"auto_send", "min_weight", "window"}."""
    store = request.app[STORE]
    hub = request.app[SCANS]
    data = await _body(request)
    out: Dict[str, Any] = {}
    if "url" in data:
        if str(data["url"] or "").strip():
            try:
                url = sm.clean_url(data["url"])
                info = await sm.Spoolman(request.app[SESSION], url).info()
            except sm.SpoolmanError as e:
                return _err(409, str(e))
            out["version"] = info.get("version")
        else:
            url = ""
        store.config["spoolman"] = {"url": url}
        hub.set_spoolman(url)
    if any(k in data for k in ("auto_send", "min_weight", "window")):
        opts = dict(store.config["scale_send"])
        try:
            if "auto_send" in data:
                opts["auto_send"] = bool(data["auto_send"])
            if "min_weight" in data:
                opts["min_weight"] = int(data["min_weight"])
            if "window" in data:
                opts["window"] = int(data["window"])
        except (TypeError, ValueError):
            return _err(400, "min_weight and window are whole numbers")
        if not (0 <= opts["min_weight"] <= 5000 and 10 <= opts["window"] <= 3600):
            return _err(400, "min_weight is 0 to 5000 g, window 10 to 3600 s")
        store.config["scale_send"] = opts
        hub.configure_scale(opts)
    store.save()
    return web.json_response({**_spoolman_view(request.app), **out})


async def target(request: web.Request) -> web.Response:
    """{"printer": id, "" (no printer: Spoolman only) or "page" (This page
    only: test scans), "slot": n} — where the next scans go."""
    store = request.app[STORE]
    data = await _body(request)
    pid = str(data.get("printer") or "")
    if pid and pid != "page":
        if _printer_or_404(request.app, pid).get("pending"):
            return _err(409, "that printer was shared by a web page and isn't approved on LaneTag Link's page yet")
    slot = data.get("slot") or 0
    if not isinstance(slot, int) or slot < 0 or slot > 64:
        return _err(400, "slot must be 0 (ask on the printer) or a slot number")
    store.config["target"] = {"printer": pid, "slot": slot}
    request.app[SCANS].target = store.config["target"]
    store.save()
    return web.json_response({"target": store.config["target"]})


def _printer_or_404(app: web.Application, pid: str) -> Dict[str, Any]:
    try:
        return app[STORE].printer(pid)
    except KeyError:
        raise web.HTTPNotFound(text="no such printer")


async def scans(request: web.Request) -> web.Response:
    return web.json_response({"scans": request.app[SCANS].scans})


async def events(request: web.Request) -> web.StreamResponse:
    """Server-sent events: scan, reader."""
    hub = request.app[SCANS]
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    await resp.prepare(request)
    q = hub.listen()
    try:
        await resp.write(b": hello\n\n")
        while True:
            try:
                ev = await asyncio.wait_for(q.get(), 15)
            except asyncio.TimeoutError:
                await resp.write(b": keepalive\n\n")
                continue
            data = json.dumps(ev["data"], separators=(",", ":"))
            await resp.write(f"event: {ev['event']}\ndata: {data}\n\n".encode())
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        hub.unlisten(q)
    return resp


async def _plugin_call(request: web.Request, endpoint: str, body: Dict[str, Any], method: str = "POST"):
    p = _printer(request)
    if p.get("pending"):
        return _err(403, "that printer was shared by a web page and isn't approved on LaneTag Link's page yet")
    try:
        return web.json_response({"result": await _plugin(request.app, p["id"]).call(endpoint, body, method)})
    except MoonrakerError as e:
        return _err(502 if not e.status else 409, str(e))


async def printer_slots(request: web.Request) -> web.Response:
    """LaneTag for Klipper's info: slots, the scan waiting for one, ..."""
    return await _plugin_call(request, "info", {}, "GET")


async def printer_assign(request: web.Request) -> web.Response:
    data = await _body(request)
    slot = data.get("slot")
    if not isinstance(slot, int) or slot < 1:
        return _err(400, "slot must be a slot number")
    return await _plugin_call(request, "assign", {"slot": slot})


async def printer_cancel(request: web.Request) -> web.Response:
    return await _plugin_call(request, "cancel", {})


# --- app ---------------------------------------------------------------------

def make_app(store: Store, port: int, open_reader: bool = True, embedded: bool = False) -> web.Application:
    """Link's app. embedded=True: a sub-application of another aiohttp server
    (PrintWarden mounts it at /lanetag/); see security.make_middleware."""
    app = web.Application(middlewares=[make_middleware(port, lambda: app.get(PAIRING), embedded=embedded,
                                                       more_hosts=lambda: store.config.get("hosts", []))],
                          client_max_size=1024 * 1024)
    app[STORE] = store
    app[EMBEDDED] = embedded
    app.on_response_prepare.append(add_cors)

    async def on_startup(app: web.Application) -> None:
        app[SESSION] = aiohttp.ClientSession()
        app[DISCOVERY] = Discovery(app[SESSION])
        hub = ScanHub(app[SESSION], lambda pid: _plugin(app, pid))
        app[PAIRING] = Pairing(store.config, store.save,
                               lambda: hub.publish("pairing", {"waiting": app[PAIRING].waiting()}))
        hub.target = store.config["target"]
        app[SCANS] = hub
        hub.set_spoolman(store.config["spoolman"].get("url", ""))
        hub.configure_scale(store.config["scale_send"])
        loop = asyncio.get_running_loop()

        def changed(which: str) -> None:
            hub.publish(which, app[READER if which == "reader" else SCALE].snapshot())
            hub.on_scale(_scale_status(app))
            hub.publish("weigh", hub.scale_summary())

        app[READER] = readers.ReaderService(loop, hub.on_tag, lambda: changed("reader"))
        app[SCALE] = readers.ReaderService(loop, hub.on_tag, lambda: changed("scale"), role="scale")
        if open_reader and readers_on(app):
            await _open_saved_ports(app)

    async def on_shutdown(app: web.Application) -> None:
        await asyncio.to_thread(app[READER].close)
        await asyncio.to_thread(app[SCALE].close)
        await app[SCANS].close()

    async def on_cleanup(app: web.Application) -> None:
        await app[SESSION].close()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    r = app.router
    r.add_get("/", index)
    r.add_get("/app.js", app_js)
    r.add_get("/api/status", status)
    r.add_post("/api/settings", settings)
    r.add_get("/api/printers", printers)
    r.add_post("/api/printers", save_printer)
    r.add_post("/api/printers/{pid}/delete", delete_printer)
    r.add_post("/api/printers/{pid}/forget_host_key", forget_host_key)
    r.add_get("/api/printers/{pid}/access", check_access)
    r.add_post("/api/printers/{pid}/access/plan", plan_access)
    r.add_post("/api/printers/{pid}/access/apply", apply_access)
    r.add_get("/api/discover", discover_status)
    r.add_post("/api/discover", discover_start)
    r.add_get("/api/readers", reader_status)
    r.add_post("/api/readers", reader_open)
    r.add_post("/api/readers/find", reader_find)
    r.add_post("/api/scale", reader_scale)
    r.add_post("/api/scale/port", scale_open)
    r.add_post("/api/scans/{sid:\\d+}/weigh", weigh)
    r.add_post("/api/scans/{sid:\\d+}/resend", resend)
    r.add_post("/api/scans/{sid:\\d+}/undo_weight", undo_weight)
    r.add_post("/api/rescan", rescan)
    r.add_post("/api/phone/scan", phone_scan)
    r.add_get("/api/phone/tag/{sid}", phone_tag_for_spool)
    r.add_post("/api/pair", pair_request)
    r.add_get("/api/pair/{rid}", pair_poll)
    r.add_get("/api/pages", pages_list)
    r.add_post("/api/pages/{rid}/answer", pages_answer)
    r.add_post("/api/pages/paired/{page}/remove", pages_remove)
    r.add_get("/api/printers/{pid}/moonraker/{path:.+}", proxy)
    r.add_get("/api/via/{host}/{port:\\d+}/{path:.+}", proxy_via)
    r.add_post("/api/via/{host}/{port:\\d+}/{path:.+}", proxy_via)
    r.add_delete("/api/via/{host}/{port:\\d+}/{path:.+}", proxy_via)
    r.add_patch("/api/via/{host}/{port:\\d+}/{path:.+}", proxy_via)
    r.add_put("/api/via/{host}/{port:\\d+}/{path:.+}", proxy_via)
    r.add_post("/api/pages/paired/{page}/grants", pages_grants)
    r.add_post("/api/printers/share", share_printers)
    r.add_post("/api/printers/{pid}/approve", approve_printer)
    r.add_post("/api/spoolman/pending", spoolman_pending)
    r.add_get("/api/stations", stations_list)
    r.add_post("/api/stations", station_save)
    r.add_post("/api/stations/{sid}/delete", station_delete)
    r.add_get("/api/stations/{sid}/status", station_status)
    r.add_get("/api/stations/{sid}/slots", station_slots)
    r.add_post("/api/stations/{sid}/{action}", station_action)
    r.add_get("/api/spoolman", spoolman_get)
    r.add_get("/api/spoolman/candidates", spoolman_candidates)
    r.add_post("/api/spoolman", spoolman_set)
    r.add_post("/api/target", target)
    r.add_get("/api/scans", scans)
    r.add_get("/api/events", events)
    r.add_get("/api/printers/{pid}/slots", printer_slots)
    r.add_post("/api/printers/{pid}/assign", printer_assign)
    r.add_post("/api/printers/{pid}/cancel", printer_cancel)
    return app
