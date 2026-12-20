"""Spoolman through Moonraker's [spoolman] proxy, so Spoolman's address is
configured once, in Moonraker. Blocking calls; run them off the reactor.

Tags are matched to spools by UID in Spoolman's own tag list (0.27 and
later), the spool's "card_uids" extra field (comma-separated hex, the
convention zmod_afclite and the Snapmaker U1 SpoolLink apps use) or
nfc2klipper's "nfc_id" field."""

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

CARD_UIDS_FIELD = "card_uids"
NFC_ID_FIELD = "nfc_id"
# OrcaSlicer's filament id ("OF..."), kept on the Spoolman filament (the
# lane-status-spec key, from spoolman-lane-sync).
ORCA_FILAMENT_ID_FIELD = "orca_filament_id"
CARD_UIDS_FIELD_DEFINITION = {
    "name": "Card UIDs",
    "field_type": "text",
    "order": 1,
    "default_value": json.dumps(""),
}
TIMEOUT = 30.0
LOGGER = logging.getLogger("lanetag_klipper")

DENSITY = {
    "PLA": 1.24, "PETG": 1.27, "ABS": 1.04, "ASA": 1.07, "TPU": 1.21,
    "PA": 1.14, "PC": 1.20, "PCTG": 1.23, "PVA": 1.23, "HIPS": 1.04,
    "PP": 0.90,
}


class SpoolmanError(IOError):
    pass


def normalize_uid(uid):
    text = "".join(ch for ch in str(uid) if ch not in ": -").upper()
    try:
        int(text, 16)
    except ValueError:
        return None
    return text


def _extra_text(spool, field):
    raw = (spool.get("extra") or {}).get(field) or ""
    try:
        decoded = json.loads(raw)
        if isinstance(decoded, str):
            raw = decoded
    except (TypeError, ValueError):
        pass
    return str(raw)


def merged_extra(entity, **fields):
    """entity's extra with fields set, for a PATCH. Spoolman merges extra per
    key, but Spoolman-compatible servers (Kiln's microspool) replace the whole
    object, so a PATCH always sends every key."""
    extra = dict(entity.get("extra") or {})
    extra.update(fields)
    return extra


def linked_uids(spool):
    """UIDs in Spoolman's own tag list (0.27 and later)."""
    return [u for u in (normalize_uid(t.get("uid") or "") for t in spool.get("tags") or []
                        if isinstance(t, dict)) if u]


def card_uids(spool):
    """UIDs in the spool's card_uids field only: the one PAXX SpoolLink and
    zmod_afclite read, so a UID only in the tag list is not enough there."""
    return [u for u in (normalize_uid(u) for u in _extra_text(spool, CARD_UIDS_FIELD).split(","))
            if u]


def spool_uids(spool):
    uids = card_uids(spool)
    uid = normalize_uid(_extra_text(spool, NFC_ID_FIELD))
    if uid:
        uids.append(uid)
    return uids + linked_uids(spool)


def is_bound(spool, uid):
    """uid is in card_uids and, where Spoolman has one, its tag list."""
    return uid in card_uids(spool) and ("tags" not in spool or uid in linked_uids(spool))


TAG_KIND_FORMATS = {"type2": "ntag", "mifare_classic": "mifare_classic",
                    "type4": "type4", "type5": "iso15693"}


def tag_format(kind, filament):
    """Spoolman's tag "format": the decoder that read it (as LaneTag Station Wi-Fi sends
    it), else the chip family."""
    if filament is not None and filament.fmt and filament.fmt != "Text":
        return filament.fmt.lower()
    return TAG_KIND_FORMATS.get(kind)


def spool_title(spool):
    filament = spool.get("filament") or {}
    vendor = (filament.get("vendor") or {}).get("name")
    # Filament names often repeat the vendor or material ("PLA SnapSpeed"),
    # so words already in the title are dropped.
    words = []
    for part in (vendor, filament.get("material"), filament.get("name")):
        for word in str(part or "").split():
            if word.lower() not in (w.lower() for w in words):
                words.append(word)
    return " ".join(words) or "spool %s" % spool.get("id")


def orca_filament_id(spool):
    """The OrcaSlicer filament id on the spool's filament, or None. Only a
    string id is used: a number is a Spoolman filament id, and a Bambu "GF"
    code needs Orca's translation table, which the printer does not have."""
    filament = (spool or {}).get("filament") or {}
    value = _extra_text(filament, ORCA_FILAMENT_ID_FIELD).strip()
    if not value or value.isdigit() or value.upper().startswith("GF"):
        return None
    return value


def spool_color(spool):
    filament = spool.get("filament") or {}
    colors = [filament.get("color_hex") or ""]
    colors += str(filament.get("multi_color_hexes") or "").split(",")
    for color in colors:
        color = str(color).replace("#", "").strip().upper()[:6]
        if len(color) == 6:
            try:
                int(color, 16)
                return color
            except ValueError:
                pass
    return None


class Spoolman(object):
    def __init__(self, moonraker_url):
        self.url = moonraker_url.rstrip("/") + "/server/spoolman/proxy"

    def request(self, method, path, query=None, body=None):
        payload = {"request_method": method, "path": path, "use_v2_response": True}
        if query:
            payload["query"] = urllib.parse.urlencode(query)
        if body is not None:
            payload["body"] = body
        request = urllib.request.Request(
            self.url, data=json.dumps(payload).encode(), method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                reply = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise SpoolmanError("Moonraker has no [spoolman] section")
            raise SpoolmanError("Moonraker answered HTTP %d" % exc.code)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise SpoolmanError("Moonraker unreachable: %s" % exc)
        result = reply.get("result") or {}
        error = result.get("error")
        if error:
            message = error.get("message") if isinstance(error, dict) else error
            raise SpoolmanError("Spoolman: %s" % message)
        return result.get("response")

    def get_spool(self, spool_id):
        spool = self.request("GET", "/v1/spool/%d" % int(spool_id))
        if not isinstance(spool, dict) or "id" not in spool:
            raise SpoolmanError("Spoolman has no spool %s" % spool_id)
        return spool

    def measure_spool(self, spool_id, grams):
        """Tell Spoolman the spool weighs grams with its empty spool (what a
        scale shows); Spoolman takes the empty spool's weight off and keeps
        the rest as the remaining filament. Returns the updated spool."""
        spool = self.request("PUT", "/v1/spool/%d/measure" % int(spool_id), body={"weight": grams})
        if not isinstance(spool, dict) or "id" not in spool:
            raise SpoolmanError("Spoolman did not take the weight of spool %s" % spool_id)
        return spool

    def patch_spool(self, spool_id, fields):
        spool = self.request("PATCH", "/v1/spool/%d" % int(spool_id), body=fields)
        if not isinstance(spool, dict) or "id" not in spool:
            raise SpoolmanError("Spoolman did not update spool %s" % spool_id)
        return spool

    def patch_filament(self, filament_id, fields):
        filament = self.request("PATCH", "/v1/filament/%d" % int(filament_id), body=fields)
        if not isinstance(filament, dict) or "id" not in filament:
            raise SpoolmanError("Spoolman did not update filament %s" % filament_id)
        return filament

    def find_spool_by_uid(self, uid):
        uid = normalize_uid(uid)
        spools = self.request("GET", "/v1/spool", {"allow_archived": "false"}) or []
        for spool in spools:
            if uid in spool_uids(spool):
                return spool
        return None

    def find_spools_by_filament(self, filament):
        """Spools whose filament has the tag's vendor, material and color:
        how a spool's second tag (Snapmaker spools have one on each side)
        or a tag never bound to its spool is still found."""
        if not (filament.brand and filament.material and filament.color):
            return []
        brand = filament.brand.lower()
        material = filament.material.upper()
        color = filament.color.replace("#", "").upper()[:6]
        found = []
        for spool in self.request("GET", "/v1/spool", {"allow_archived": "false"}) or []:
            spool_filament = spool.get("filament") or {}
            vendor = str((spool_filament.get("vendor") or {}).get("name") or "").lower()
            if vendor == brand and str(spool_filament.get("material") or "").upper() == material                     and spool_color(spool) == color:
                found.append(spool)
        return found

    def ensure_card_field(self):
        fields = self.request("GET", "/v1/field/spool") or []
        if not any(f.get("key") == CARD_UIDS_FIELD for f in fields):
            self.request("POST", "/v1/field/spool/" + CARD_UIDS_FIELD,
                         body=CARD_UIDS_FIELD_DEFINITION)

    def link_tag(self, spool, uid, fmt=None):
        """Link uid in Spoolman's own tag list, where Spoolman has one (its
        spools then carry "tags"). A tag held by another spool or filament
        is left there."""
        uid = normalize_uid(uid)
        if "tags" not in spool or not uid or uid in linked_uids(spool):
            return
        body = {"uid": uid}
        if fmt:
            body["format"] = fmt
        try:
            self.request("POST", "/v1/spool/%d/tag" % spool["id"], body=body)
        except SpoolmanError as exc:
            LOGGER.info("lanetag_klipper: tag %s not linked to spool %s: %s", uid, spool["id"], exc)

    def bind_uid(self, spool, uid, fmt=None):
        """Add uid to the spool's card_uids, removing it from other spools,
        and to Spoolman's own tag list."""
        uid = normalize_uid(uid)
        if not uid:
            return spool
        # A UID already in card_uids (written by an older LaneTag for Klipper or by
        # zmod_afclite) still gets linked in the tag list.
        self.link_tag(spool, uid, fmt)
        if uid in card_uids(spool):
            return spool
        self.ensure_card_field()
        for other in self.request("GET", "/v1/spool", {"allow_archived": "true"}) or []:
            if other.get("id") != spool["id"] and uid in spool_uids(other):
                remaining = [u for u in _extra_text(other, CARD_UIDS_FIELD).split(",")
                             if normalize_uid(u) and normalize_uid(u) != uid]
                self.request("PATCH", "/v1/spool/%d" % other["id"], body={
                    "extra": merged_extra(other, **{CARD_UIDS_FIELD: json.dumps(",".join(remaining))})})
        # The PATCH sends the whole extra (merged_extra), so start from the
        # spool as it is now, not as the caller last read it.
        try:
            spool = self.get_spool(spool["id"])
        except SpoolmanError:
            pass
        uids = [u for u in _extra_text(spool, CARD_UIDS_FIELD).split(",") if normalize_uid(u)]
        if uid not in [normalize_uid(u) for u in uids]:
            uids.append(uid)
        return self.request("PATCH", "/v1/spool/%d" % spool["id"], body={
            "extra": merged_extra(spool, **{CARD_UIDS_FIELD: json.dumps(",".join(uids))})})

    def create_spool(self, filament, uid, fmt=None):
        """Vendor, filament and spool for a decoded tag, reusing an existing
        vendor and filament with the same name, material and color."""
        vendor_id = None
        if filament.brand:
            vendors = self.request("GET", "/v1/vendor", {"name": filament.brand}) or []
            match = [v for v in vendors if str(v.get("name", "")).lower() == filament.brand.lower()]
            vendor = match[0] if match else self.request(
                "POST", "/v1/vendor", body={"name": filament.brand})
            vendor_id = vendor["id"]
        name = filament.name or " ".join([filament.material or ""] + list(filament.modifiers)).strip()
        query = {"material": filament.material or ""}
        if vendor_id is not None:
            query["vendor.id"] = vendor_id
        if filament.color:
            query["color_hex"] = filament.color
        existing = [f for f in self.request("GET", "/v1/filament", query) or []
                    if (f.get("name") or "") == name]
        if existing:
            spool_filament = existing[0]
        else:
            body = {
                "name": name or "Unnamed",
                "material": filament.material,
                "density": DENSITY.get((filament.material or "").split("-")[0], 1.24),
                "diameter": filament.diameter or 1.75,
            }
            if vendor_id is not None:
                body["vendor_id"] = vendor_id
            if filament.color:
                body["color_hex"] = filament.color
            if filament.extra_colors:
                body["multi_color_hexes"] = ",".join([filament.color] + filament.extra_colors)
                body["multi_color_direction"] = "coaxial"
                body.pop("color_hex", None)
            if filament.weight:
                body["weight"] = filament.weight
            if filament.nozzle_temp:
                body["settings_extruder_temp"] = filament.nozzle_temp
            if filament.bed_temp:
                body["settings_bed_temp"] = int(filament.bed_temp)
            if filament.external_id:
                body["external_id"] = str(filament.external_id)
            spool_filament = self.request("POST", "/v1/filament", body=body)
        self.ensure_card_field()
        spool_body = {
            "filament_id": spool_filament["id"],
            "extra": {CARD_UIDS_FIELD: json.dumps(normalize_uid(uid) or "")},
        }
        if filament.weight:
            spool_body["initial_weight"] = filament.weight
        spool = self.request("POST", "/v1/spool", body=spool_body)
        self.link_tag(spool, uid, fmt)
        return spool
