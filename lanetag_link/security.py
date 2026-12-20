"""Who may use Link's web API.

Link drives printers, so a web page on the internet must never be able to
use it through the user's browser:

- Link listens on 127.0.0.1 only (local mode), so other computers can't
  reach it at all.
- Every request's Host must be one of Link's own names. That stops DNS
  rebinding, where a hostile site points its own name at 127.0.0.1.
- A request with an Origin header must come from Link's own page. Link
  sends no CORS headers, so other pages can't read its answers either.
- Requests that change things must be JSON, which a plain HTML form can't
  send.
"""

from __future__ import annotations

from typing import Iterable, Set

from aiohttp import web

LOCAL_NAMES = ("localhost", "127.0.0.1", "[::1]")


def allowed_hosts(port: int, extra: Iterable[str] = ()) -> Set[str]:
    hosts = {f"{n}:{port}" for n in LOCAL_NAMES}
    if port == 80:
        hosts |= set(LOCAL_NAMES)
    hosts |= set(extra)
    return hosts


def make_middleware(port: int, extra_hosts: Iterable[str] = ()):
    hosts = allowed_hosts(port, extra_hosts)
    origins = {f"http://{h}" for h in hosts}

    @web.middleware
    async def guard(request: web.Request, handler):
        host = (request.headers.get("Host") or "").lower()
        if host not in hosts:
            return web.Response(status=421, text="LaneTag Link: unknown host name\n")
        origin = request.headers.get("Origin")
        if origin is not None and origin.lower() not in origins:
            return web.Response(status=403, text="LaneTag Link: other web pages can't use this API\n")
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.content_type != "application/json":
                return web.Response(status=415, text="LaneTag Link: send JSON\n")
        resp = await handler(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    return guard
