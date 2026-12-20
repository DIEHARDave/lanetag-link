"""Link's web page and JSON API."""

from __future__ import annotations

import ipaddress
from importlib import resources
from typing import Any, Dict

import aiohttp
from aiohttp import web

from . import __version__, access
from .discovery import Discovery
from .security import make_middleware
from .store import Store

STORE = web.AppKey("store", Store)
SESSION = web.AppKey("session", aiohttp.ClientSession)
DISCOVERY = web.AppKey("discovery", Discovery)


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


# --- app ---------------------------------------------------------------------

def make_app(store: Store, port: int) -> web.Application:
    app = web.Application(middlewares=[make_middleware(port)], client_max_size=1024 * 1024)
    app[STORE] = store

    async def on_startup(app: web.Application) -> None:
        app[SESSION] = aiohttp.ClientSession()
        app[DISCOVERY] = Discovery(app[SESSION])

    async def on_cleanup(app: web.Application) -> None:
        await app[SESSION].close()

    app.on_startup.append(on_startup)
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
    return app
