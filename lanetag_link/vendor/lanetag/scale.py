"""A scale on the reader: a LaneTag Bridge with a load cell (HX711) or a
Bluetooth kitchen scale reports the weight on its pan. When a spool is
scanned and then set on the scale, its weight goes to Spoolman, which takes
the empty spool's weight off and keeps the rest as the filament left
(PUT /spool/{id}/measure).

The rules match LaneTag (the Wi-Fi reader): the first settled weight after
a scan is sent, and again when it changes; a spool still on the pan from
the last send is not taken for the next scanned one."""

import time


def _has_spool(scan):
    """scan has a spool for a weight: a Spoolman spool, or a local one
    (Scan.can_weigh)."""
    can_weigh = getattr(scan, "can_weigh", None)
    return bool(can_weigh) if can_weigh is not None else bool(getattr(scan, "spool", None))


class ScaleSync(object):
    """Decides when the weight on the pan belongs to the last scan. Plain
    logic (no I/O): the reader thread feeds it the bridge's scale status."""

    def __init__(self, auto_send=True, min_weight=50, window=120., min_change=2):
        self.auto_send = auto_send
        # Less than this on the pan is a hand, not a spool.
        self.min_weight = min_weight
        # A weight is sent on its own for this long after a scan.
        self.window = window
        # A settled weight this much off the last one sent is sent again
        # (the spool was put down again, or swapped for another).
        self.min_change = min_change
        self.status = None      # the bridge's last scale status, or None
        self.sent = None        # the last weight sent (dict), or None
        self._sent_scan = None
        self.held_until = 0.    # time.time() until which nothing goes on its own

    def update(self, status):
        self.status = status if isinstance(status, dict) else None

    def connected(self):
        return self.status is not None and self.status.get("state") == "connected"

    def weight(self):
        """(grams, settled, moves) on the pan, or None when not known."""
        status = self.status
        if not self.connected() or "grams" not in status:
            return None
        return int(status["grams"]), bool(status.get("settled")), int(status.get("moves", 0))

    def hold(self, seconds, now=None):
        """A scale page or screen is open: weights go only when asked (an
        empty spool set down to be weighed is not the spool's weight)."""
        self.held_until = (time.time() if now is None else now) + seconds

    def held(self, now=None):
        return (time.time() if now is None else now) < self.held_until

    def due(self, scan, now=None):
        """The grams to send for scan now, or None."""
        if not self.auto_send or scan is None or not _has_spool(scan):
            return None
        now = time.time() if now is None else now
        if self.held(now):
            return None
        if now - scan.time > self.window:
            return None
        weight = self.weight()
        if weight is None:
            return None
        grams, settled, moves = weight
        if not settled or grams < self.min_weight:
            return None
        if self._sent_scan is scan and abs(self.sent["grams"] - grams) < self.min_change:
            return None
        # A spool still on the pan from the last send is not the newly
        # scanned one: the pan has to move first.
        if self._sent_scan is not None and self._sent_scan is not scan and self.sent["moves"] == moves:
            return None
        return grams

    def manual(self, scan):
        """NFC_WEIGH: (grams, "") to send for scan now, or (None, why not)."""
        if scan is None:
            return None, "scan a spool's tag first"
        if not _has_spool(scan):
            return None, "the last tag has no Spoolman spool (%s)" % (scan.spoolman_note or "not in Spoolman")
        if self.status is None:
            return None, "the reader has no scale"
        if not self.connected():
            return None, "the scale is %s" % self.status.get("state", "not connected")
        if self.status.get("needs_zero"):
            return None, "the scale's zero is not known yet: empty the pan and run NFC_SCALE_TARE"
        weight = self.weight()
        if weight is None:
            if self.status.get("calibrated") is False:
                return None, "the load cell is not calibrated (NFC_SCALE_CALIBRATE)"
            return None, "no weight from the scale yet"
        grams, settled, moves = weight
        if not settled:
            return None, "the weight has not settled yet"
        if grams <= 0:
            return None, "nothing on the scale"
        return grams, ""

    def record(self, scan, grams, ok, message, spool_id=None, now=None):
        weight = self.weight()
        self._sent_scan = scan
        self.sent = {
            "grams": grams,
            "moves": weight[2] if weight else 0,
            "ok": ok,
            "message": message,
            "spool_id": spool_id,
            "time": time.time() if now is None else now,
        }

    def summary(self):
        """For get_status: None without a scale on the reader."""
        status = self.status
        if status is None or status.get("state") == "off":
            return None
        out = {
            "source": status.get("source"),
            "state": status.get("state"),
            "device": status.get("device"),
            "grams": None,
            "settled": False,
        }
        weight = self.weight()
        if weight is not None:
            out["grams"], out["settled"] = weight[0], weight[1]
        if status.get("needs_zero"):
            out["needs_zero"] = True
        if status.get("calibrated") is False:
            out["calibrated"] = False
        if status.get("error"):
            out["error"] = status["error"]
        if self.sent is not None:
            out["sent"] = dict((k, v) for k, v in self.sent.items() if k != "moves")
        out["held"] = self.held()
        return out

    def describe(self):
        """One line for NFC_STATUS, or None without a scale."""
        summary = self.summary()
        if summary is None:
            return None
        text = "Scale: %s %s" % (summary.get("device") or summary.get("source"), summary.get("state"))
        if summary["grams"] is not None:
            text += ", %d g%s" % (summary["grams"], "" if summary["settled"] else " (moving)")
        elif summary.get("needs_zero"):
            text += ", empty the pan and run NFC_SCALE_TARE"
        elif summary.get("calibrated") is False:
            text += ", not calibrated (NFC_SCALE_TARE, then NFC_SCALE_CALIBRATE GRAMS=)"
        if summary.get("error"):
            text += " (%s)" % summary["error"]
        if self.sent is not None:
            text += "\n  Last weight: %s" % self.sent["message"]
        return text


SAVE_KINDS = ("empty", "full", "current")


def _weight(value):
    """A weight from Spoolman (None, 0 or a number) as a float, None when
    not set."""
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def plan_save(what, grams, spool):
    """What to write to Spoolman for the weight on the scale, as the scale
    page's Empty / Full buttons mean it:

    - empty: the empty spool weighs grams: the spool's spool_weight, and
      the filament's spool_weight when the filament has none yet.
    - full: a full spool weighs grams: the spool's initial_weight is grams
      less the empty spool, nothing used yet; the filament's weight when
      the filament has none yet.

    Returns (spool_patch, filament_patch or None, message); raises
    ValueError with the reason it can't."""
    filament = spool.get("filament") or {}
    if what == "empty":
        patch_filament = {"spool_weight": grams} if _weight(filament.get("spool_weight")) is None else None
        return ({"spool_weight": grams}, patch_filament,
                "empty spool %d g saved%s" % (grams, " (also for the filament)" if patch_filament else ""))
    if what == "full":
        empty = _weight(spool.get("spool_weight")) or _weight(filament.get("spool_weight"))
        if empty is None:
            raise ValueError("the empty spool weight is not known: weigh the empty spool"
                             " (Empty) or set it in Spoolman first")
        net = int(round(grams - empty))
        if net <= 0:
            raise ValueError("%d g is not more than the empty spool (%d g)" % (grams, empty))
        patch_filament = {"weight": net} if _weight(filament.get("weight")) is None else None
        return ({"initial_weight": net, "used_weight": 0}, patch_filament,
                "full spool saved: %d g of filament%s" % (
                    net, " (also for the filament)" if patch_filament else ""))
    raise ValueError("unknown weight kind %r" % (what,))
