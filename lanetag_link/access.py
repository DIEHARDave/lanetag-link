"""Can Link (and the user's web pages) reach a printer's Moonraker, and the fix if not.

Two things can be missing in Moonraker's ``[authorization]``:

- ``trusted_clients`` lacks this computer, so Moonraker answers Link with
  401. Link needs that (or a Moonraker API key) for everything else.
- ``cors_domains`` lacks a web page that calls printers straight from the
  browser (Pegboard / PrintWarden Lite), so the browser blocks it.

The fix goes through Moonraker when Link is already trusted (it reads the
config files, uploads the edited one, restarts Moonraker). When it isn't,
it goes through SSH. Either way the user sees the exact change first,
the edited file is backed up, and nothing is restarted while printing.
"""

from __future__ import annotations

import asyncio
import posixpath
import time
from typing import Any, Dict, List, Optional

import aiohttp

from . import moonconf
from .moonraker import Moonraker, MoonrakerError, local_ip_toward
from .ssh import PrinterShell, SshError
from .store import Store

BUSY_STATES = ("printing", "paused")


class AccessError(Exception):
    pass


def _backup_suffix() -> str:
    return time.strftime(".bak-lanetag-link-%Y%m%d-%H%M%S")


async def check(session: aiohttp.ClientSession, store: Store, printer: Dict[str, Any]) -> Dict[str, Any]:
    host, port = printer["host"], int(printer.get("moonraker_port") or 7125)
    api_key = store.secret(printer["id"], "api_key")
    mr = Moonraker(session, host, port, api_key)
    out: Dict[str, Any] = {"host": host, "reachable": False, "trusted": False, "api_key_ok": None,
                           "ui_name": "", "ui_name_from": "",
                           "can_manage": False, "origins": {}, "state": "", "error": "", "link_ip": ""}
    try:
        # In a container the address found here is the container's own; the
        # printer sees the host's, which the user sets (Settings > link_ip).
        out["link_ip"] = store.config.get("link_ip") or local_ip_toward(host, port)
    except OSError as e:
        out["error"] = f"no route to {host}: {e}"
        return out
    try:
        status, _, _ = await mr.request("GET", "/server/info", use_key=False)
    except MoonrakerError as e:
        out["error"] = str(e)
        return out
    out["reachable"] = True
    out["trusted"] = status == 200
    if status not in (200, 401, 403):
        out["error"] = f"Moonraker answered HTTP {status}"
    if api_key:
        st, _, _ = await mr.request("GET", "/server/info")
        out["api_key_ok"] = st == 200
    out["can_manage"] = out["trusted"] or bool(out["api_key_ok"])
    for origin in store.config.get("origins", []):
        try:
            _, _, headers = await mr.request("GET", "/server/info", use_key=False, origin=origin)
            out["origins"][origin] = headers.get("Access-Control-Allow-Origin") == origin
        except MoonrakerError:
            out["origins"][origin] = None
    if out["can_manage"]:
        try:
            out["state"] = await mr.print_state()
        except MoonrakerError:
            pass
        out["ui_name"], out["ui_name_from"] = await mr.ui_name()
    need: Dict[str, List[str]] = {}
    if not out["can_manage"]:
        need["trusted_clients"] = [out["link_ip"]]
    missing = [o for o, ok in out["origins"].items() if ok is False]
    if missing:
        need["cors_domains"] = missing
    out["needs"] = need
    out["ok"] = out["reachable"] and not need and not out["error"]
    return out


# --- reading the whole config, through Moonraker or SSH ------------------------

class MoonrakerFiles:
    route = "moonraker"

    def __init__(self, mr: Moonraker):
        self.mr = mr

    async def _map(self, name: str, sections: List[str], prefixes: List[str]) -> tuple[Optional[str], Optional[str]]:
        """Where Moonraker's config root holds a listed file, checked by its sections.

        Moonraker names files relative to the folder of the file it was
        started with, else by absolute path, and the config root may be a
        symlink of that folder (Zmod) or another folder entirely (Kiln). A
        file counts as found only when the root's copy has the same sections.
        """
        tries: List[str] = []
        if name.startswith("/"):
            for pre in prefixes:
                if name.startswith(pre.rstrip("/") + "/"):
                    tries.append(name[len(pre.rstrip("/")) + 1:])
        elif not name.startswith(".."):
            tries.append(name)
        for rel in tries:
            try:
                text = await self.mr.read_config_file(rel)
            except MoonrakerError:
                continue
            if text is not None and sorted(s.name for s in moonconf.scan(text)[0]) == sorted(sections):
                return rel, text
        return None, None

    async def make_plan(self, printer: Dict[str, Any], want: Dict[str, List[str]]) -> tuple[moonconf.Plan, str]:
        cfg = await self.mr.server_config()
        listed_raw = cfg.get("files") or []
        if not listed_raw:
            raise AccessError("Moonraker didn't list its config files")
        roots = await self.mr.roots()
        prefixes = [roots["config"]] if roots.get("config") else []
        server_file = next((f["filename"] for f in listed_raw
                            if f["filename"].startswith("/") and "server" in f["sections"]), None)
        if server_file:
            prefixes.append(posixpath.dirname(server_file))
        listed: List[moonconf.ListedFile] = []
        for f in listed_raw:
            rel, text = await self._map(f["filename"], f["sections"], prefixes)
            listed.append(moonconf.ListedFile(f["filename"], f["sections"], rel, text))
        prefer = printer.get("conf_target") or None
        if all(f.path is not None for f in listed):
            files = {f.path: f.text or "" for f in listed}
            main = listed[0].path or ""
            extra: List[str] = []
            for _, pattern in moonconf.include_patterns(main, files.get, moonconf.glob_from_list(list(files))):
                d = posixpath.dirname(pattern)
                if "*" not in d:
                    for n in await self.mr.list_config_dir(d):
                        p = posixpath.join(d, n)
                        if p not in files:
                            extra.append(p)
            return moonconf.plan_auth(main, files, want, extra, prefer=prefer), main
        orig = (cfg.get("orig") or {}).get(moonconf.AUTH, {})
        before = {o: [v.strip() for v in str(orig.get(o, "")).splitlines() if v.strip()] for o in want}
        return moonconf.plan_auth_listed(listed, before, want, prefer=prefer), listed[0].name

    async def write(self, path: str, text: str, is_new: bool, main: str) -> Optional[str]:
        backup = None
        if not is_new:
            backup = path + _backup_suffix()
            await self.mr.copy_config_file(path, backup)
        await self.mr.upload_config_file(path, text)
        return backup

    async def restart(self, printer: Dict[str, Any]) -> str:
        await self.mr.restart()
        return "restarted Moonraker"

    def close(self) -> None:
        pass


class SshFiles:
    route = "ssh"

    def __init__(self, sh: PrinterShell):
        self.sh = sh

    async def make_plan(self, printer: Dict[str, Any], want: Dict[str, List[str]]) -> tuple[moonconf.Plan, str]:
        main = printer.get("moonraker_conf") or await self.sh.find_moonraker_conf()
        if not main:
            raise AccessError("couldn't find moonraker.conf on the printer; enter its path in the printer's settings")
        files: Dict[str, str] = {}
        todo = [main]
        while todo and len(files) < 100:
            path = todo.pop(0)
            if path in files:
                continue
            text = await self.sh.read(path)
            if text is None:
                if path == main:
                    raise AccessError(f"can't read {main} over SSH")
                continue
            files[path] = text
            for inc in moonconf.scan(text)[1]:
                pattern = inc.pattern if inc.pattern.startswith("/") else posixpath.normpath(
                    posixpath.join(posixpath.dirname(path), inc.pattern))
                todo += await self.sh.glob(pattern)
        return moonconf.plan_auth(main, files, want, prefer=printer.get("conf_target") or None), main

    async def write(self, path: str, text: str, is_new: bool, main: str) -> Optional[str]:
        why = ssh_write_refused(path)
        if why:
            raise AccessError(why)
        return await self.sh.write(path, text, _backup_suffix(), owner_like=main)

    async def restart(self, printer: Dict[str, Any]) -> str:
        return await self.sh.restart_moonraker(printer.get("restart_cmd", ""))

    def close(self) -> None:
        self.sh.close()


async def _open_files(session: aiohttp.ClientSession, store: Store, printer: Dict[str, Any], status: Dict[str, Any],
                      route: str):
    if route == "auto":
        route = "moonraker" if status["can_manage"] else "ssh"
    if route == "moonraker":
        if not status["can_manage"]:
            raise AccessError("Moonraker doesn't trust this computer yet: fix it over SSH, or enter an API key")
        mr = Moonraker(session, printer["host"], int(printer.get("moonraker_port") or 7125),
                       store.secret(printer["id"], "api_key"))
        return MoonrakerFiles(mr)
    try:
        sh = await PrinterShell.open(printer["host"], int(printer.get("ssh_port") or 22),
                                     printer.get("ssh_user") or "root", store.secret(printer["id"], "ssh_password"),
                                     printer.get("ssh_key_file", ""), printer.get("ssh_host_key", ""))
    except SshError as e:
        raise AccessError(str(e)) from e
    if not printer.get("ssh_host_key"):
        store.set_host_key(printer["id"], sh.fingerprint)
    return SshFiles(sh)


async def plan(session: aiohttp.ClientSession, store: Store, printer: Dict[str, Any],
               route: str = "auto") -> Dict[str, Any]:
    status = await check(session, store, printer)
    if not status["reachable"]:
        raise AccessError(status["error"] or "the printer's Moonraker doesn't answer")
    out: Dict[str, Any] = {"status": status, "route": None, "file": None, "diff": "", "before": {}, "after": {}}
    if not status["needs"]:
        return out
    fs = await _open_files(session, store, printer, status, route)
    try:
        p, main = await fs.make_plan(printer, status["needs"])
    except (moonconf.PlanError, MoonrakerError, SshError) as e:
        raise AccessError(str(e)) from e
    finally:
        fs.close()
    out.update(route=fs.route, file=p.file, new_file=p.is_new_file, diff=moonconf.unified_diff(p),
               before=p.before, after=p.after, main=main, restart_only=p.file is None)
    return out


async def apply(session: aiohttp.ClientSession, store: Store, printer: Dict[str, Any], route: str = "auto",
                expect_diff: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """Make the change ``plan`` showed, restart Moonraker, check again. The
    plan's diff is required: what is written is always what was shown."""
    if expect_diff is None:
        raise AccessError("look at the change first (plan), then apply that one")
    status = await check(session, store, printer)
    if not status["reachable"]:
        raise AccessError(status["error"] or "the printer's Moonraker doesn't answer")
    if not status["needs"]:
        return {"changed": False, "status": status}
    if status["state"] in BUSY_STATES and not force:
        raise AccessError(f"the printer is {status['state']}: try again when it's idle")
    fs = await _open_files(session, store, printer, status, route)
    try:
        p, main = await fs.make_plan(printer, status["needs"])
        diff = moonconf.unified_diff(p)
        if expect_diff is not None and diff != expect_diff:
            raise AccessError("the printer's config changed since you looked: check the change again")
        backup = None
        if p.file is not None:
            backup = await fs.write(p.file, p.new_text, p.is_new_file, main)
        # p.file None: the files already have it, Moonraker just hasn't been
        # restarted since (an earlier change, or one made by hand).
        restarted = await fs.restart(printer)
    except (moonconf.PlanError, MoonrakerError, SshError) as e:
        raise AccessError(str(e)) from e
    finally:
        fs.close()
    after = await _wait_for_moonraker(session, store, printer)
    return {"changed": True, "route": fs.route, "file": p.file, "backup": backup, "restart": restarted,
            "status": after}


# Over SSH Link writes as the printer's user (often root): only config files,
# never where an [include] could point it at the system's own folders.
# (Printers keep configs in /home/*/printer_data, /root/printer_data,
# /usr/data (Zmod, Creality), /opt/config, /oem/printer_data, /home/klipper...)
_SYSTEM_DIRS = ("/etc/", "/bin/", "/sbin/", "/lib", "/boot/", "/proc/", "/sys/", "/dev/", "/run/",
                "/usr/bin/", "/usr/sbin/", "/usr/lib", "/usr/share/", "/usr/local/bin/", "/usr/local/lib",
                "/var/spool/", "/var/lib/", "/root/.", "/home/root/.")


def ssh_write_refused(path: str) -> Optional[str]:
    norm = posixpath.normpath(path)
    if not norm.startswith("/") or norm != path.rstrip("/"):
        return f"won't write {path}: not a plain absolute path"
    if not norm.endswith((".conf", ".cfg")):
        return f"won't write {path}: Fix access only writes .conf and .cfg files"
    if norm.startswith(_SYSTEM_DIRS) or "/." in norm:
        return f"won't write {path}: outside the printer's config folders"
    return None


async def _wait_for_moonraker(session, store, printer, timeout: float = 45.0) -> Dict[str, Any]:
    await asyncio.sleep(3)
    deadline = time.monotonic() + timeout
    status: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        status = await check(session, store, printer)
        if status["reachable"] and not status["error"]:
            return status
        await asyncio.sleep(2)
    return status
