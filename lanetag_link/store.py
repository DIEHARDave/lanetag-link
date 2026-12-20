"""Link's settings on disk.

Two files in the settings folder:

- ``config.json``: everything that is safe to show or export (printers,
  web pages to allow, the port).
- ``secrets.json``: SSH passwords, Moonraker API keys. Readable by the
  user only, never sent to the browser, never in an export.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

DEFAULT_PORT = 7140
APP_DIR_NAME = "LaneTag Link"

# Web pages that call printers straight from the browser and need to be in
# Moonraker's cors_domains: Pegboard / PrintWarden Lite on the Workshop site.
DEFAULT_ORIGINS = ["https://projects.die-hard.net"]

PRINTER_FIELDS = {
    "id": str,
    "name": str,  # the name typed in (or found when added): used when the UI has none
    "ui_name": str,  # the name set in Fluidd, else Mainsail, as last seen ("" = none)
    "ui_name_from": str,  # "fluidd" or "mainsail"
    "host": str,
    "kind": str,  # moonraker | flashforge | bambu | creality | anycubic | spoolman
    "model": str,
    "method": str,
    "moonraker_port": int,
    "ssh_user": str,
    "ssh_port": int,
    "ssh_key_file": str,  # a private key file on this computer ("" = ~/.ssh defaults)
    "ssh_host_key": str,  # fingerprint seen on the first connect (trust on first use)
    "moonraker_conf": str,  # moonraker.conf path on the printer ("" = find it)
    "conf_target": str,  # file to write [authorization] changes to ("" = pick)
    "restart_cmd": str,  # SSH command that restarts Moonraker ("" = try the usual ones)
    "pending": bool,  # shared by a web page and not approved on Link's page yet: not used
    "shared_by": str,  # the web page that shared it
}
SECRET_FIELDS = ("ssh_password", "api_key")


def display_name(p: Dict[str, Any]) -> str:
    return p.get("ui_name") or p.get("name") or p.get("host", "")


def settings_dir() -> Path:
    env = os.environ.get("LANETAG_LINK_HOME")
    if env:
        return Path(env)
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return base / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "lanetag-link"


def _write_json(path: Path, data: Any, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
        if private and os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def clean_printer(raw: Dict[str, Any], old: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    p: Dict[str, Any] = dict(old or {})
    for key, typ in PRINTER_FIELDS.items():
        if key in raw and raw[key] is not None:
            try:
                p[key] = typ(raw[key]) if typ is not str else str(raw[key]).strip()
            except (TypeError, ValueError):
                raise ValueError(f"{key}: not a valid {typ.__name__}")
    if not p.get("host"):
        raise ValueError("host: required")
    p.setdefault("id", uuid.uuid4().hex[:8])
    p.setdefault("name", p["host"])
    p.setdefault("kind", "moonraker")
    p.setdefault("moonraker_port", 7125)
    p.setdefault("ssh_user", "root")
    p.setdefault("ssh_port", 22)
    return p


class Store:
    def __init__(self, folder: Optional[Path] = None):
        self.folder = Path(folder) if folder else settings_dir()
        self.config_path = self.folder / "config.json"
        self.secrets_path = self.folder / "secrets.json"
        self.config: Dict[str, Any] = _read_json(self.config_path, {})
        self.secrets: Dict[str, Dict[str, str]] = _read_json(self.secrets_path, {})
        self.config.setdefault("port", DEFAULT_PORT)
        self.config.setdefault("origins", list(DEFAULT_ORIGINS))
        self.config.setdefault("printers", [])
        self.config.setdefault("subnets", [])
        # The reader to open at start: path, vid, pid, serial (see readers.match_port).
        self.config.setdefault("reader", {})
        # Where scans go: a printer id ("" = nowhere) and a fixed slot (0 = prompt).
        self.config.setdefault("target", {"printer": "", "slot": 0})
        # A second LaneTag Bridge for its scale only, like "reader".
        self.config.setdefault("scale", {})
        # Spoolman Link talks to directly ("" = none), and when the weight on
        # the scale goes to the last scanned spool (lanetag-klipper's ScaleSync).
        self.config.setdefault("spoolman", {"url": ""})
        self.config.setdefault("scale_send", {"auto_send": True, "min_weight": 50, "window": 120})

    def save(self) -> None:
        _write_json(self.config_path, self.config)
        _write_json(self.secrets_path, self.secrets, private=True)

    # --- printers ---

    @property
    def printers(self) -> List[Dict[str, Any]]:
        return self.config["printers"]

    def printer(self, pid: str) -> Dict[str, Any]:
        for p in self.printers:
            if p["id"] == pid:
                return p
        raise KeyError(pid)

    def secret(self, pid: str, key: str) -> str:
        return self.secrets.get(pid, {}).get(key, "")

    def public_printer(self, p: Dict[str, Any]) -> Dict[str, Any]:
        """name: Fluidd's, else Mainsail's, else the typed one (manual_name),
        the order PrintWarden and Pegboard use."""
        out = dict(p)
        out["manual_name"] = p.get("name", "")
        out["name"] = display_name(p)
        for key in SECRET_FIELDS:
            out[key + "_set"] = bool(self.secret(p["id"], key))
        return out

    def upsert_printer(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        pid = raw.get("id")
        old = None
        if pid:
            old = self.printer(pid)
        p = clean_printer(raw, old)
        moved = old is not None and (old.get("host") != p["host"] or
                                     int(old.get("moonraker_port") or 7125) != int(p.get("moonraker_port") or 7125))
        if moved:
            p["ssh_host_key"] = ""  # a new address means a new host key
            # Saved secrets never follow a printer to another address: they
            # would be sent there. Entered again with the change, they stay.
            for key in SECRET_FIELDS:
                if not raw.get(key):
                    self.secrets.get(p["id"], {}).pop(key, None)
        elif old is not None and int(old.get("ssh_port") or 22) != int(p.get("ssh_port") or 22) and not raw.get("ssh_password"):
            self.secrets.get(p["id"], {}).pop("ssh_password", None)  # nor to another SSH port
        if old is None:
            self.printers.append(p)
        else:
            self.printers[self.printers.index(old)] = p
        sec = self.secrets.setdefault(p["id"], {})
        for key in SECRET_FIELDS:
            # "" clears a secret; a missing key leaves it alone.
            if key in raw and raw[key] is not None:
                if raw[key]:
                    sec[key] = str(raw[key])
                else:
                    sec.pop(key, None)
        if not sec:
            self.secrets.pop(p["id"], None)
        self.save()
        return p

    def set_ui_name(self, pid: str, name: str, source: str) -> bool:
        """Keep the name Fluidd or Mainsail has now. True when it changed."""
        p = self.printer(pid)
        if (p.get("ui_name", ""), p.get("ui_name_from", "")) == (name, source):
            return False
        p["ui_name"], p["ui_name_from"] = name, source
        self.save()
        return True

    def remove_printer(self, pid: str) -> None:
        self.config["printers"] = [p for p in self.printers if p["id"] != pid]
        self.secrets.pop(pid, None)
        self.save()

    def set_host_key(self, pid: str, fingerprint: str) -> None:
        self.printer(pid)["ssh_host_key"] = fingerprint
        self.save()
