"""A small Moonraker client: only what Link needs."""

from __future__ import annotations

import asyncio
import socket
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=8, connect=3)


class MoonrakerError(Exception):
    def __init__(self, msg: str, status: int = 0):
        super().__init__(msg)
        self.status = status


def local_ip_toward(host: str, port: int = 7125) -> str:
    """The address this computer uses to reach ``host`` (what the printer sees)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, port))  # UDP: picks a route, sends nothing
        return s.getsockname()[0]
    finally:
        s.close()


class Moonraker:
    def __init__(self, session: aiohttp.ClientSession, host: str, port: int = 7125, api_key: str = ""):
        self.session = session
        self.base = f"http://{host}:{port}"
        self.api_key = api_key

    def _headers(self, use_key: bool = True, origin: Optional[str] = None) -> Dict[str, str]:
        h: Dict[str, str] = {}
        if use_key and self.api_key:
            h["X-Api-Key"] = self.api_key
        if origin:
            h["Origin"] = origin
        return h

    async def request(self, method: str, path: str, *, use_key: bool = True, origin: Optional[str] = None,
                      raw: bool = False, **kw) -> Tuple[int, Any, Dict[str, str]]:
        try:
            async with self.session.request(method, self.base + path, headers=self._headers(use_key, origin),
                                            timeout=TIMEOUT, **kw) as r:
                body: Any
                if raw:
                    body = await r.text(errors="replace")
                else:
                    try:
                        body = await r.json(content_type=None)
                    except (ValueError, aiohttp.ContentTypeError):
                        body = None
                return r.status, body, dict(r.headers)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise MoonrakerError(f"no answer from {self.base}: {e.__class__.__name__}") from e

    async def result(self, method: str, path: str, **kw) -> Any:
        status, body, _ = await self.request(method, path, **kw)
        if status not in (200, 201):  # uploads answer 201 Created
            msg = ""
            if isinstance(body, dict):
                msg = (body.get("error") or {}).get("message", "")
            raise MoonrakerError(f"{path}: HTTP {status} {msg}".strip(), status)
        return (body or {}).get("result")

    # --- reads ---

    async def info(self) -> Dict[str, Any]:
        return await self.result("GET", "/server/info")

    async def print_state(self) -> str:
        res = await self.result("GET", "/printer/objects/query?print_stats=state")
        return ((res or {}).get("status", {}).get("print_stats", {}) or {}).get("state", "")

    async def objects(self) -> List[str]:
        res = await self.result("GET", "/printer/objects/list")
        return list((res or {}).get("objects", []))

    async def db_item(self, namespace: str, key: str) -> Any:
        try:
            res = await self.result("GET", f"/server/database/item?namespace={quote(namespace)}&key={quote(key)}")
        except MoonrakerError:
            return None
        return (res or {}).get("value")

    async def ui_name(self) -> Tuple[str, str]:
        """(name, "fluidd" or "mainsail") the owner gave the printer in its web
        UI, or ("", ""). Fluidd's instanceName first, then Mainsail's
        printername: the order PrintWarden's monitor and Pegboard use."""
        for namespace, key in (("fluidd", "uiSettings.general.instanceName"),
                               ("mainsail", "general.printername")):
            value = await self.db_item(namespace, key)
            if isinstance(value, str) and value.strip():
                return value.strip(), namespace
        return "", ""

    async def server_config(self) -> Dict[str, Any]:
        """/server/config: parsed and raw ("orig") settings, and the files in reading order."""
        return await self.result("GET", "/server/config") or {}

    async def roots(self) -> Dict[str, str]:
        res = await self.result("GET", "/server/files/roots")
        return {r["name"]: r["path"] for r in (res or [])}

    async def read_config_file(self, rel: str) -> Optional[str]:
        status, body, _ = await self.request("GET", "/server/files/config/" + quote(rel), raw=True)
        if status == 404:
            return None
        if status != 200:
            raise MoonrakerError(f"reading {rel}: HTTP {status}", status)
        return body

    async def list_config_dir(self, rel_dir: str) -> List[str]:
        path = "config/" + rel_dir if rel_dir else "config"
        try:
            res = await self.result("GET", "/server/files/directory?path=" + quote(path))
        except MoonrakerError as e:
            if e.status == 404:
                return []
            raise
        return [f["filename"] for f in (res or {}).get("files", [])]

    # --- writes ---

    async def copy_config_file(self, src: str, dest: str) -> None:
        await self.result("POST", "/server/files/copy", json={"source": "config/" + src, "dest": "config/" + dest})

    async def upload_config_file(self, rel: str, text: str) -> None:
        d, _, name = rel.rpartition("/")
        form = aiohttp.FormData()
        form.add_field("root", "config")
        if d:
            form.add_field("path", d)
        form.add_field("file", text.encode("utf-8"), filename=name, content_type="application/octet-stream")
        await self.result("POST", "/server/files/upload", data=form)

    async def restart(self) -> None:
        await self.result("POST", "/server/restart")
