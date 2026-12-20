"""Checks for Link's proxies (printers' Moonraker, Spoolman): what a paired
web page asks for is exactly what reaches the printer, and what comes back
can't run as a page in Link's own origin.

- Paths: plain segments only (letters, digits, and . _ ~ @ + - and space).
  No "%" at all (aiohttp decodes once; a double-encoded "../" would
  otherwise survive and be decoded again on the way out), no backslash, no
  empty, "." or ".." segments. The URL is built with yarl and checked again
  after building.
- Queries: no repeated keys (the check would see the first value, the
  printer the last); Link's own token is dropped.
- Answers: at most MAX_BODY bytes; HTML, XML and SVG are sent as plain
  text, and every answer gets a sandboxing CSP, nosniff and "attachment",
  so opening a proxy URL in a browser never runs it as a page.
"""

from __future__ import annotations

import re
from typing import Dict, Optional, Tuple

import aiohttp
from aiohttp import web
from yarl import URL

MAX_BODY = 64 * 1024 * 1024
_SEGMENT = re.compile(r"[A-Za-z0-9._~@+\- ]+")
# Types a browser could run or render as a document: sent as plain text.
_ACTIVE_TYPES = {"text/html", "application/xhtml+xml", "image/svg+xml", "application/xml", "text/xml",
                 "application/javascript", "text/javascript"}
PROXY_HEADERS = {
    "Content-Security-Policy": "sandbox; default-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "Content-Disposition": "attachment",
    "Cache-Control": "no-store",
}


def check_path(path: str) -> Optional[str]:
    """None when path is plain segments, else why not."""
    if "%" in path or "\\" in path:
        return "no encoded or escaped characters in paths"
    for seg in path.split("/"):
        if seg in ("", ".", "..") or not _SEGMENT.fullmatch(seg):
            return "that path is not passed on"
    return None


def checked_query(request: web.Request) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """The request's query as a plain dict (no token), or why not."""
    out: Dict[str, str] = {}
    for k, v in request.query.items():
        if k == "token":
            continue
        if k in out:
            return None, f"repeated query key {k!r}"
        out[k] = v
    return out, None


def build_url(scheme: str, host: str, port: int, path: str, query: Dict[str, str]) -> Tuple[Optional[URL], Optional[str]]:
    try:
        url = URL.build(scheme=scheme, host=host, port=port, path="/" + path, query=query)
    except (ValueError, TypeError) as e:
        return None, f"not a valid address: {e}"
    if url.path != "/" + path or url.host != host:
        return None, "that path is not passed on"
    return url, None


async def read_limited(r: aiohttp.ClientResponse) -> Optional[bytes]:
    """The answer's body, or None when it is larger than MAX_BODY."""
    if r.content_length is not None and r.content_length > MAX_BODY:
        return None
    buf = bytearray()
    async for chunk in r.content.iter_chunked(65536):
        buf += chunk
        if len(buf) > MAX_BODY:
            return None
    return bytes(buf)


def safe_response(r: aiohttp.ClientResponse, body: bytes) -> web.Response:
    ctype = (r.content_type or "application/octet-stream").lower()
    charset = r.charset
    if ctype in _ACTIVE_TYPES:
        ctype, charset = "text/plain", charset or "utf-8"
    resp = web.Response(body=body, status=r.status, content_type=ctype, charset=charset)
    resp.headers.update(PROXY_HEADERS)
    return resp
