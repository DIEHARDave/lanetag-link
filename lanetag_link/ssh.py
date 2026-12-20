"""SSH to a printer, for the one job Moonraker can't do for Link: trusting
Link in the first place.

Printers run a mix of OpenSSH and dropbear, often without an SFTP server
and with BusyBox tools, so everything here is plain ``sh`` commands.
"""

from __future__ import annotations

import fnmatch
import posixpath
import shlex
from typing import Dict, List, Optional

import asyncssh

CONNECT_TIMEOUT = 10

# Where moonraker.conf lives on the printers we know, when Moonraker's own
# command line doesn't say.
KNOWN_CONF_PATHS = [
    "$HOME/printer_data/config/moonraker.conf",
    "/home/*/printer_data/config/moonraker.conf",
    "/root/printer_data/config/moonraker.conf",
    "/opt/config/moonraker.conf",  # Zmod
    "/usr/data/printer_data/config/moonraker.conf",  # Creality K1 family
    "/home/*/klipper_config/moonraker.conf",  # older layouts
]

RESTART_SCRIPT = r"""
units=$(systemctl list-units --all --plain --no-legend 'moonraker*.service' 2>/dev/null | awk '{print $1}')
if [ -n "$units" ]; then
  for u in $units; do systemctl restart "$u" 2>/dev/null || sudo -n systemctl restart "$u" || exit 4; done
  exit 0
fi
found=0
for s in /etc/init.d/*moonraker*; do
  [ -x "$s" ] || continue
  found=1
  "$s" restart || exit 4
done
[ "$found" = 1 ] && exit 0
exit 3
"""


class SshError(Exception):
    pass


class HostKeyChanged(SshError):
    pass


class PrinterShell:
    """One SSH session to a printer."""

    def __init__(self, conn: asyncssh.SSHClientConnection, fingerprint: str):
        self.conn = conn
        self.fingerprint = fingerprint

    @classmethod
    async def open(cls, host: str, port: int, user: str, password: str = "", key_file: str = "",
                   expect_fingerprint: str = "") -> "PrinterShell":
        opts: Dict = dict(host=host, port=port, username=user or "root", known_hosts=None,
                          connect_timeout=CONNECT_TIMEOUT)
        if password:
            opts["password"] = password
        if key_file:
            opts["client_keys"] = [key_file]
        try:
            conn = await asyncssh.connect(**opts)
        except (OSError, asyncssh.Error) as e:
            raise SshError(f"SSH to {user}@{host}:{port} failed: {e}") from e
        key = conn.get_server_host_key()
        fp = key.get_fingerprint() if key else ""
        if expect_fingerprint and fp != expect_fingerprint:
            conn.close()
            raise HostKeyChanged(
                f"the printer's SSH host key changed (was {expect_fingerprint}, now {fp}). If you reinstalled "
                "its firmware, clear the saved key in the printer's settings; otherwise something else may "
                "be answering at that address.")
        return cls(conn, fp)

    def close(self) -> None:
        self.conn.close()

    async def run(self, cmd: str, input: Optional[str] = None, check: bool = True) -> asyncssh.SSHCompletedProcess:
        try:
            res = await self.conn.run(cmd, input=input, check=False)
        except (OSError, asyncssh.Error) as e:
            raise SshError(f"SSH command failed: {e}") from e
        if check and res.exit_status != 0:
            err = (res.stderr or res.stdout or "").strip().splitlines()
            raise SshError(f"`{cmd.splitlines()[0][:60]}` failed ({res.exit_status}): {err[-1] if err else ''}")
        return res

    # --- finding and reading the config ---

    async def find_moonraker_conf(self) -> Optional[str]:
        res = await self.run("ps -eo args 2>/dev/null || ps w 2>/dev/null || ps", check=False)
        for line in (res.stdout or "").splitlines():
            if "moonraker" not in line or "python" not in line:
                continue
            args = line.split()
            for flag in ("-c", "--configfile"):
                if flag in args and args.index(flag) + 1 < len(args):
                    path = args[args.index(flag) + 1]
                    if await self.is_file(path):
                        return path
            for flag in ("-d", "--datapath"):
                if flag in args and args.index(flag) + 1 < len(args):
                    path = posixpath.join(args[args.index(flag) + 1], "config", "moonraker.conf")
                    if await self.is_file(path):
                        return path
        script = "for f in " + " ".join(KNOWN_CONF_PATHS) + '; do [ -f "$f" ] && echo "$f"; done'
        res = await self.run(script, check=False)
        found = [x for x in (res.stdout or "").splitlines() if x.strip()]
        return found[0] if found else None

    async def is_file(self, path: str) -> bool:
        res = await self.run(f"[ -f {shlex.quote(path)} ]", check=False)
        return res.exit_status == 0

    async def read(self, path: str) -> Optional[str]:
        res = await self.run(f"cat -- {shlex.quote(path)}", check=False)
        if res.exit_status != 0:
            return None
        return res.stdout or ""

    async def list_dir(self, path: str) -> List[str]:
        res = await self.run(f"ls -1A -- {shlex.quote(path)}", check=False)
        if res.exit_status != 0:
            return []
        return [posixpath.join(path, n) for n in (res.stdout or "").splitlines() if n]

    async def glob(self, pattern: str) -> List[str]:
        d, base = posixpath.split(pattern)
        if any(c in d for c in "*?["):
            return []  # wildcards in folder names: Moonraker allows it, no printer we know uses it
        return sorted(p for p in await self.list_dir(d) if fnmatch.fnmatchcase(posixpath.basename(p), base))

    # --- writing ---

    async def write(self, path: str, text: str, backup_suffix: str, owner_like: str) -> Optional[str]:
        """Write ``text`` to ``path``. Returns the backup's path (None for a new file)."""
        q = shlex.quote(path)
        backup = None
        if await self.is_file(path):
            backup = path + backup_suffix
            await self.run(f"cp -p -- {q} {shlex.quote(backup)}")
        else:
            await self.run(f"mkdir -p -- {shlex.quote(posixpath.dirname(path))}")
        await self.run(f"cat > {q}", input=text)
        # Keep files owned like moonraker.conf, so Mainsail/Fluidd can still edit them.
        await self.run(f"chown $(stat -c %u:%g -- {shlex.quote(owner_like)}) -- {q}", check=False)
        return backup

    async def restart_moonraker(self, custom: str = "") -> str:
        if custom:
            await self.run(custom)
            return "ran: " + custom
        res = await self.run(RESTART_SCRIPT, check=False)
        if res.exit_status == 0:
            return "restarted Moonraker"
        if res.exit_status == 3:
            raise SshError("couldn't find how this printer starts Moonraker: restart Moonraker yourself "
                           "(or reboot the printer), or set a restart command in the printer's settings")
        raise SshError("restarting Moonraker failed: " + (res.stderr or res.stdout or "").strip()[-200:])
