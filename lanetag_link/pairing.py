"""Web pages paired with Link, such as Pegboard.

A page on an allowed origin (Settings > Web pages that may use Link) asks to
pair; Link's own page shows the request with a short code, which the asking
page shows too, and the user allows or denies it there. An allowed page gets
a token once. With it, that page (and only from that origin) may use the
parts of Link's API listed in PAGE_ROUTES: never settings, SSH or config
changes.

Tokens are kept only as SHA-256 hashes in config.json; the page keeps the
token itself. Removing a page on Link's page revokes its token.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

PENDING_TTL = 300        # seconds a request waits for an answer
MAX_PENDING = 5
DEFAULT_PAGES = ["https://projects.die-hard.net"]

# What a paired page may do: (method, route) as aiohttp names it.
PAGE_ROUTES = {
    ("GET", "/api/status"),
    ("GET", "/api/printers"),
    ("GET", "/api/readers"),
    ("GET", "/api/scans"),
    ("GET", "/api/events"),
    ("GET", "/api/discover"),
    ("POST", "/api/discover"),
    ("GET", "/api/spoolman"),
    ("GET", "/api/printers/{pid}/slots"),
    ("GET", "/api/printers/{pid}/moonraker/{path}"),
    ("GET", "/api/via/{host}/{port}/{path}"),
    ("POST", "/api/via/{host}/{port}/{path}"),
    ("PATCH", "/api/via/{host}/{port}/{path}"),
    ("PUT", "/api/via/{host}/{port}/{path}"),
    ("DELETE", "/api/via/{host}/{port}/{path}"),
    ("POST", "/api/printers/share"),
    ("POST", "/api/target"),
    ("POST", "/api/printers/{pid}/assign"),
    ("POST", "/api/printers/{pid}/cancel"),
    ("POST", "/api/scale"),
    ("POST", "/api/rescan"),
    ("POST", "/api/phone/scan"),        # a phone in Pegboard reads a tag (Web NFC)
    ("GET", "/api/phone/tag/{sid}"),    # what that phone writes for a spool
    ("POST", r"/api/scans/{sid}/weigh"),
    ("POST", r"/api/scans/{sid}/resend"),
    ("POST", r"/api/scans/{sid}/undo_weight"),
}
# Changes a paired page may make on printers through Link, each only once the
# user allows that kind for that page on Link's page (Settings > Web pages
# that use Link). Anything not listed here is never passed on.
GRANTS = {
    "files": "Read and change files on printers: plugin installs, layouts (config files can run code on the printer)",
    "printer": "Send G-code and control prints",
    "system": "Restart and update printer software and plugins",
    "spoolman": "Change spools and filaments in Spoolman",
}
WRITE_RULES = [
    ("POST", r"server/files/(upload|directory|move|copy)", "files"),
    ("POST", r"server/database/item", "files"),  # tool bookkeeping only: web.WRITE_NAMESPACES
    ("DELETE", r"server/files/(directory|(config|gcodes)/.+)", "files"),
    ("POST", r"printer/gcode/script", "printer"),
    ("POST", r"printer/print/(start|pause|resume|cancel)", "printer"),
    ("POST", r"server/spoolman/spool_id", "printer"),
    ("POST", r"server/lanetag/scale", "printer"),
    ("POST", r"(server/restart|printer/restart|printer/firmware_restart)", "system"),
    ("POST", r"machine/services/(start|stop|restart)", "system"),
    # "client": Moonraker 0.9's name for "upgrade" (the Sovol M1D)
    ("POST", r"machine/update/(upgrade|client|refresh|recover|rollback)", "system"),
    ("POST", r"server/(paxx_settings|deltakit|flsun_plugins)/[a-z_]+", "system"),
    ("POST", r"server/hydrakit/set", "system"),  # HydraKit (Sovol M1D): a plugin on or off
]


def write_grant(method: str, path: str) -> Optional[str]:
    """The grant a change needs, or None when Link never passes it on."""
    for m, pattern, grant in WRITE_RULES:
        if m == method and re.fullmatch(pattern, path):
            return grant
    return None


# Asked by a page that is not paired yet.
PAIR_ROUTES = {("POST", "/api/pair"), ("GET", "/api/pair/{rid}")}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Pairing:
    def __init__(self, config: Dict[str, Any], save: Callable[[], None],
                 on_change: Callable[[], None] = lambda: None):
        self.config = config
        self.save = save
        self.on_change = on_change
        config.setdefault("pages", list(DEFAULT_PAGES))
        config.setdefault("paired", [])
        self.pending: Dict[str, Dict[str, Any]] = {}

    # --- allowed origins ---------------------------------------------------------

    def allowed(self, origin: str) -> bool:
        return origin.lower().rstrip("/") in {o.lower() for o in self.config["pages"]}

    # --- requests ------------------------------------------------------------------

    def _expire(self) -> None:
        now = time.time()
        for rid, r in list(self.pending.items()):
            if r["state"] == "pending" and now - r["created"] > PENDING_TTL:
                r["state"] = "expired"
            if now - r["created"] > PENDING_TTL * 2:
                del self.pending[rid]

    def request(self, origin: str, name: str) -> Dict[str, Any]:
        self._expire()
        waiting = [r for r in self.pending.values() if r["state"] == "pending"]
        if len(waiting) >= MAX_PENDING:
            raise ValueError("too many pairing requests are waiting: answer them on Link's page first")
        rid = uuid.uuid4().hex[:12]
        r = {"id": rid, "origin": origin.rstrip("/"), "name": (str(name or "").strip() or "A web page")[:40],
             "code": "%04d" % secrets.randbelow(10000), "created": time.time(), "state": "pending", "token": None}
        self.pending[rid] = r
        self.on_change()
        return {"id": rid, "code": r["code"], "expires_in": PENDING_TTL}

    def poll(self, rid: str, origin: str) -> Dict[str, Any]:
        """The asking page's view of its request; the token comes once."""
        self._expire()
        r = self.pending.get(rid)
        if r is None or r["origin"].lower() != origin.lower().rstrip("/"):
            return {"state": "expired"}
        out: Dict[str, Any] = {"state": r["state"]}
        if r["state"] == "allowed" and r["token"]:
            out["token"] = r["token"]
            out["page"] = r["page_id"]
            r["token"] = None  # handed over: never again
            del self.pending[rid]
        return out

    def answer(self, rid: str, allow: bool) -> None:
        self._expire()
        r = self.pending.get(rid)
        if r is None or r["state"] != "pending":
            raise KeyError(rid)
        if not allow:
            r["state"] = "denied"
        else:
            token = secrets.token_urlsafe(32)
            page = {"id": uuid.uuid4().hex[:8], "origin": r["origin"], "name": r["name"],
                    "created": time.time(), "last_used": 0, "token_sha256": _hash(token)}
            self.config["paired"].append(page)
            self.save()
            r.update(state="allowed", token=token, page_id=page["id"])
        self.on_change()

    def waiting(self) -> List[Dict[str, Any]]:
        self._expire()
        return [{k: r[k] for k in ("id", "origin", "name", "code", "created")}
                for r in self.pending.values() if r["state"] == "pending"]

    # --- paired pages ---------------------------------------------------------------

    def paired(self) -> List[Dict[str, Any]]:
        return [{**{k: p[k] for k in ("id", "origin", "name", "created", "last_used")}, "grants": p.get("grants", [])}
                for p in self.config["paired"]]

    def set_grants(self, page_id: str, grants: List[str]) -> None:
        for p in self.config["paired"]:
            if p["id"] == page_id:
                p["grants"] = sorted(g for g in set(grants) if g in GRANTS)
                self.save()
                self.on_change()
                return
        raise KeyError(page_id)

    def remove(self, page_id: str) -> None:
        before = len(self.config["paired"])
        self.config["paired"] = [p for p in self.config["paired"] if p["id"] != page_id]
        if len(self.config["paired"]) == before:
            raise KeyError(page_id)
        self.save()
        self.on_change()

    def check(self, token: str, origin: str) -> Optional[Dict[str, Any]]:
        """The paired page this token belongs to, if it is used from that
        page's origin."""
        if not token:
            return None
        h = _hash(token)
        for p in self.config["paired"]:
            if secrets.compare_digest(p["token_sha256"], h) and p["origin"].lower() == origin.lower().rstrip("/"):
                now = time.time()
                if now - p.get("last_used", 0) > 60:  # don't write the file on every request
                    p["last_used"] = now
                    self.save()
                return p
        return None
