"""Who may use Link's web API.

Link drives printers, so a web page on the internet must never be able to
use it through the user's browser:

- Link listens on 127.0.0.1 only (local mode), so other computers can't
  reach it at all.
- Every request's Host must be one of Link's own names. That stops DNS
  rebinding, where a hostile site points its own name at 127.0.0.1.
- Link's own page (no Origin, or Link's own origin) may do everything.
- Other pages: only origins under Settings > Web pages that may use Link,
  and only after pairing (pairing.py). They send their token as
  "Authorization: Bearer ..." (or ?token= on GET, for EventSource), and get
  CORS answers for their origin only. A paired page may use the routes in
  pairing.PAGE_ROUTES and nothing else.
- Requests that change things must be JSON, which a plain HTML form can't
  send (and which makes the browser ask first, with a CORS preflight).
"""

from __future__ import annotations

import ipaddress
import os
import re
from typing import Callable, Iterable, Optional, Set

from aiohttp import web

from .pairing import PAGE_ROUTES, PAIR_ROUTES, Pairing

LOCAL_NAMES = ("localhost", "127.0.0.1", "[::1]")

# Per-request values: the allowed page's origin (for add_cors) and the paired
# page making the request. web.RequestKey where this aiohttp has it.
_key = getattr(web, "RequestKey", None)
CORS_ORIGIN = _key("cors_origin", str) if _key else "cors_origin"
PAGE = _key("page", dict) if _key else "page"


def allowed_hosts(port: int, extra: Iterable[str] = ()) -> Set[str]:
    hosts = {f"{n}:{port}" for n in LOCAL_NAMES}
    if port == 80:
        hosts |= set(LOCAL_NAMES)
    hosts |= set(extra)
    return hosts


def lan_host_name(host: str, extra: Iterable[str] = ()) -> bool:
    """A Host header Link accepts when it runs inside another server: names
    DNS rebinding can't use. An attacker's own domain pointed at the server
    is refused; IP addresses, localhost, .local and single-label names (and
    any listed in LANETAG_LINK_HOSTS or the "hosts" setting) are fine."""
    name = host.lower()
    if name.startswith("["):
        name = name.split("]", 1)[0] + "]"
    else:
        name = name.rsplit(":", 1)[0] if name.count(":") == 1 else name
    bare = name.strip("[]")
    if name in {h.lower() for h in extra} or bare in {h.lower() for h in extra}:
        return True
    try:
        ipaddress.ip_address(bare)
        return True
    except ValueError:
        pass
    return bare == "localhost" or bare.endswith(".local") or bool(re.fullmatch(r"[a-z0-9-]+", bare))


def _cors(resp: web.StreamResponse, origin: str) -> None:
    resp.headers["Access-Control-Allow-Origin"] = origin
    resp.headers["Vary"] = "Origin"


async def add_cors(request: web.Request, response: web.StreamResponse) -> None:
    """on_response_prepare: CORS headers for an allowed page, on every answer
    (streams and raised errors included), set before the headers go out."""
    origin = request.get(CORS_ORIGIN)
    if origin:
        _cors(response, origin)


def _route(request: web.Request) -> str:
    """The route as Link names it (/api/...). Inside another server (PrintWarden
    mounts Link at /lanetag/) aiohttp's name carries that prefix: drop it, or
    no page could pair with or use an embedded Link."""
    resource = request.match_info.route.resource
    name = resource.canonical if resource is not None else ""
    i = name.find("/api/")
    return name[i:] if i > 0 else name


def _token(request: web.Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    if request.method == "GET":
        return request.query.get("token", "")
    return ""


def make_middleware(port: int, pairing: Callable[[], Optional[Pairing]], extra_hosts: Iterable[str] = (),
                    embedded: bool = False, more_hosts: Callable[[], Iterable[str]] = lambda: ()):
    """embedded: Link runs inside another server (PrintWarden, under /lanetag/),
    reached by that server's own address: any Host, and Link's own page is
    whatever page that server serves (same origin as the request)."""
    hosts = allowed_hosts(port, extra_hosts)
    own = {f"http://{h}" for h in hosts}

    def deny(status: int, text: str) -> web.Response:
        body = {"error": text}
        if status == 401:
            # Before pairing a page may know what it found: a Link, and whether it
            # is the one built into PrintWarden (Pegboard Online offers the full
            # PrintWarden then). Nothing about this computer.
            body.update(product="LaneTag Link", embedded=embedded)
        return web.json_response(body, status=status)

    @web.middleware
    async def guard(request: web.Request, handler):
        host = (request.headers.get("Host") or "").lower()
        if not embedded and host not in hosts:
            return web.Response(status=421, text="LaneTag Link: unknown host name\n")
        if embedded:
            named = [h.strip() for h in os.environ.get("LANETAG_LINK_HOSTS", "").split(",") if h.strip()]
            if not lan_host_name(host, [*named, *more_hosts()]):
                return web.Response(status=421, text="LaneTag Link: unknown host name (add it to LANETAG_LINK_HOSTS)\n")
        origin = request.headers.get("Origin")
        # Browsers say where a request comes from (Sec-Fetch-*). The API is
        # never opened as a page (a proxied answer must not become one), and a
        # request from another site always comes as CORS, with an Origin:
        # no-cors requests (<img>, forms, scripts) from other sites are refused.
        if "/api/" in request.path:
            if request.headers.get("Sec-Fetch-Mode") == "navigate":
                return web.Response(status=403, text="LaneTag Link: open Link's page, not its API\n")
            if origin is None and request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
                return web.Response(status=403, text="LaneTag Link: other web pages can't use this API\n")
        mine = own | {f"{request.scheme}://{host}"} if embedded else own
        other = origin is not None and origin.lower() not in mine
        if other:
            pg = pairing()
            if pg is None or not pg.allowed(origin):
                return web.Response(status=403, text="LaneTag Link: this web page may not use Link "
                                                     "(add it under Settings on Link's page)\n")
            request[CORS_ORIGIN] = origin  # add_cors answers this page, and only it
            if request.method == "OPTIONS":
                # CORS preflight, and Chrome's Private/Local Network Access one.
                r = web.Response(status=204)
                r.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, PUT, DELETE"
                r.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
                r.headers["Access-Control-Max-Age"] = "600"
                if request.headers.get("Access-Control-Request-Private-Network") == "true":
                    r.headers["Access-Control-Allow-Private-Network"] = "true"
                return r
            key = (request.method, _route(request))
            if key not in PAIR_ROUTES:
                page = pg.check(_token(request), origin)
                if page is None:
                    return deny(401, "not paired: pair this page with Link first")
                if key not in PAGE_ROUTES:
                    return deny(403, "paired pages can't do this; use Link's own page")
                request[PAGE] = page
        # A paired page's changes carry its token (so the browser asked first,
        # with a preflight) and may be uploads: any body type. Everything else
        # that changes something must be JSON.
        if request.method not in ("GET", "HEAD", "OPTIONS") and not request.get(PAGE):
            if request.content_type != "application/json":
                return web.Response(status=415, text="LaneTag Link: send JSON\n")
        resp = await handler(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        if "frame-ancestors" not in resp.headers.get("Content-Security-Policy", ""):
            resp.headers.setdefault("X-Frame-Options", "DENY")  # the page itself names who may frame it
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        return resp

    return guard
