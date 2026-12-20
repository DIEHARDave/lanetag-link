"""Link's web page and JSON API."""

from __future__ import annotations

import asyncio
import ipaddress
import json
from importlib import resources
from typing import Any, Dict

import aiohttp
from aiohttp import web

from . import __version__, access, readers
from .discovery import Discovery
from .moonraker import Moonraker, MoonrakerError
from .scans import PrinterPlugin, ScanHub
from .security import make_middleware
from .store import Store

STORE = web.AppKey("store", Store)
SESSION = web.AppKey("session", aiohttp.ClientSession)
DISCOVERY = web.AppKey("discovery", Discovery)
READER = web.AppKey("reader", readers.ReaderService)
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
    return web.Response(text=page, content_type="text/html",
                        headers={"Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                            "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'"})


async def status(request: web.Request) -> web.Response:
    store = request.app[STORE]
    return web.json_response({"version": __version__, "settings_folder": str(store.folder),
                              "port": store.config["port"], "origins": store.config["origins"],
                              "subnets": store.config["subnets"]})


async def settings(request: web.Request) -> web.Response:
    store = request.app[STORE]
    data = await _body(request)
    try:
        if "origins" in data:
            store.config["origins"] = [_clean_origin(o) for o in data["origins"] if str(o).strip()]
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
    return web.json_response(await access.check(request.app[SESSION], request.app[STORE], p))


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
                              "saved": store.config["reader"], "target": store.config["target"]})


async def reader_open(request: web.Request) -> web.Response:
    """{"path": "..."} opens that port and keeps it; {"path": ""} closes and forgets."""
    store = request.app[STORE]
    data = await _body(request)
    path = str(data.get("path") or "")
    service = request.app[READER]
    if not path:
        await asyncio.to_thread(service.close)
        store.config["reader"] = {}
    else:
        ports = await asyncio.to_thread(readers.list_serial_ports)
        port = next((p for p in ports if p["path"] == path), None)
        if port is None:
            return _err(404, f"{path} is not a USB serial port on this computer")
        await asyncio.to_thread(service.open, path)
        store.config["reader"] = {k: port[k] for k in ("path", "vid", "pid", "serial", "product")}
    store.save()
    return await reader_status(request)


async def reader_find(request: web.Request) -> web.Response:
    """Probe the likely ports for a PN532 or LaneTag Bridge and open the first."""
    service = request.app[READER]
    await asyncio.to_thread(service.close)
    ports = await asyncio.to_thread(readers.list_serial_ports)
    found = await asyncio.to_thread(readers.find_reader, ports)
    if found is None:
        return _err(404, "no PN532 or LaneTag Bridge answered on this computer's USB serial ports")
    store = request.app[STORE]
    await asyncio.to_thread(service.open, found["path"])
    store.config["reader"] = {k: found[k] for k in ("path", "vid", "pid", "serial", "product")}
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
    why = await request.app[READER].scale_command(command)
    if why:
        return _err(409, why)
    return web.json_response({"ok": True})


async def target(request: web.Request) -> web.Response:
    """{"printer": id or "", "slot": n} — where the next scans go."""
    store = request.app[STORE]
    data = await _body(request)
    pid = str(data.get("printer") or "")
    if pid:
        _printer_or_404(request.app, pid)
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

def make_app(store: Store, port: int, open_reader: bool = True) -> web.Application:
    app = web.Application(middlewares=[make_middleware(port)], client_max_size=1024 * 1024)
    app[STORE] = store

    async def on_startup(app: web.Application) -> None:
        app[SESSION] = aiohttp.ClientSession()
        app[DISCOVERY] = Discovery(app[SESSION])
        hub = ScanHub(app[SESSION], lambda pid: _plugin(app, pid))
        hub.target = store.config["target"]
        app[SCANS] = hub
        service = readers.ReaderService(asyncio.get_running_loop(), hub.on_tag,
                                        lambda: hub.publish("reader", app[READER].snapshot()))
        app[READER] = service
        if open_reader and store.config["reader"]:
            path = readers.match_port(store.config["reader"], await asyncio.to_thread(readers.list_serial_ports))
            if path:
                service.open(path)

    async def on_shutdown(app: web.Application) -> None:
        await asyncio.to_thread(app[READER].close)
        await app[SCANS].close()

    async def on_cleanup(app: web.Application) -> None:
        await app[SESSION].close()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    app.on_cleanup.append(on_cleanup)
    r = app.router
    r.add_get("/", index)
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
    r.add_post("/api/target", target)
    r.add_get("/api/scans", scans)
    r.add_get("/api/events", events)
    r.add_get("/api/printers/{pid}/slots", printer_slots)
    r.add_post("/api/printers/{pid}/assign", printer_assign)
    r.add_post("/api/printers/{pid}/cancel", printer_cancel)
    return app
