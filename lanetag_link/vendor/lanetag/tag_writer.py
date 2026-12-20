"""Writing a spool to a tag: OpenSpool (NTAG, ISO 15693) or OpenPrintTag
(ISO 15693), the same images LaneTag's Station Wi-Fi writes (tag_image.cpp
on its feat/tag-write branch), so a tag written by either reads the same.

SpoolData describes the spool; image() turns it into the bytes for one tag
and write_tag() puts them on the card a reader has selected."""

import json
import struct

from .tag import KIND_MIFARE_CLASSIC, KIND_TYPE2, KIND_TYPE4, KIND_TYPE5, normalize_color

OPENSPOOL_MIME = b"application/json"
OPENPRINTTAG_MIME = b"application/vnd.openprinttag"

FORMAT_AUTO = "auto"
FORMAT_OPENSPOOL = "openspool"
FORMAT_OPENPRINTTAG = "openprinttag"
FORMATS = (FORMAT_AUTO, FORMAT_OPENSPOOL, FORMAT_OPENPRINTTAG)

# Formats a tag may hold and still be overwritten.
OVERWRITABLE = ("OpenSpool", "OpenPrintTag", "Spoolman")

MAX_CC4_MEMORY = 2040        # an ISO 15693 CC of 4 bytes counts memory in 8 byte units


class WriteRefused(Exception):
    """This tag cannot take the spool; another tag may."""


class WriteFailed(Exception):
    """Writing started and did not finish."""


class SpoolData(object):
    """A spool as Spoolman describes it (LaneTag's SpoolData)."""

    def __init__(self, spool_id=0, material="", brand="", name="", color=None, alpha=None,
                 diameter=0., density=0., weight=0, used_weight=0, spool_weight=0,
                 nozzle_temp=0, bed_temp=0):
        self.spool_id = int(spool_id or 0)
        self.material = material or ""
        self.brand = brand or ""
        self.name = name or ""
        self.color = normalize_color(color) if color else None    # "RRGGBB"
        self.alpha = alpha                                          # 0-255 or None
        self.diameter = float(diameter or 0)
        self.density = float(density or 0)
        self.weight = int(weight or 0)
        self.used_weight = int(used_weight or 0)
        self.spool_weight = int(spool_weight or 0)
        self.nozzle_temp = int(nozzle_temp or 0)
        self.bed_temp = int(bed_temp or 0)

    @classmethod
    def from_spoolman(cls, spool):
        """From a Spoolman spool object (GET /api/v1/spool/<id>)."""
        filament = spool.get("filament") or {}
        vendor = filament.get("vendor") or {}
        raw = str(filament.get("color_hex") or "").lstrip("#")
        color = raw[:6] if len(raw) >= 6 else None
        if not color:
            multi = str(filament.get("multi_color_hexes") or "").split(",")
            color = next((c.strip().lstrip("#")[:6] for c in multi if len(c.strip().lstrip("#")) >= 6), None)
        alpha = None
        if len(raw) == 8:
            try:
                alpha = int(raw[6:8], 16)
            except ValueError:
                alpha = None
        return cls(
            spool_id=spool.get("id") or 0,
            material=filament.get("material") or "",
            brand=vendor.get("name") or "",
            name=filament.get("name") or "",
            color=color, alpha=alpha,
            diameter=filament.get("diameter") or 0,
            density=filament.get("density") or 0,
            weight=spool.get("initial_weight") or filament.get("weight") or 0,
            used_weight=spool.get("used_weight") or 0,
            spool_weight=spool.get("spool_weight") or filament.get("spool_weight") or 0,
            nozzle_temp=filament.get("settings_extruder_temp") or 0,
            bed_temp=filament.get("settings_bed_temp") or 0,
        )

    def title(self):
        words = [w for w in (self.brand, self.material, self.name) if w]
        text = " ".join(words) or "Filament"
        return ("#%d %s" % (self.spool_id, text)) if self.spool_id else text


# NDEF -----------------------------------------------------------------------

def record_header(type_len, payload_len):
    return 2 + (1 if payload_len < 256 else 4) + type_len


def tlv_size(message_len):
    return (2 if message_len < 0xFF else 4) + message_len


def ndef_mime_message(mime, payload):
    payload = bytes(payload)
    short = len(payload) < 256
    out = bytearray([0xC0 | (0x10 if short else 0x00) | 0x02, len(mime)])
    out += bytes([len(payload)]) if short else struct.pack(">I", len(payload))
    out += mime + payload
    return bytes(out)


def tlv_area(message, capacity):
    out = bytearray([0x03])
    if len(message) < 0xFF:
        out.append(len(message))
    else:
        out += bytes([0xFF, len(message) >> 8, len(message) & 0xFF])
    out += message
    if len(out) < capacity:
        out.append(0xFE)
    return bytes(out)


# OpenSpool --------------------------------------------------------------------

def _json_string(text):
    out = ['"']
    for ch in text:
        if ch in '"\\':
            out.append("\\" + ch)
        elif ord(ch) < 0x20:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _number(value):
    text = "%.2f" % value
    text = text.rstrip("0")
    return text.rstrip(".")


def _openspool_fitting(spool, capacity, numeric_temps):
    temp = (lambda t: str(t)) if numeric_temps else (lambda t: _json_string(str(t)))
    material = (spool.material or "PLA").upper()
    fields = [
        ("protocol", _json_string("openspool"), False),
        ("version", _json_string("1.0"), False),
        ("type", _json_string(material), False),
        ("color_hex", _json_string(spool.color or "FFFFFF"), False),
        ("brand", _json_string(spool.brand or "Generic"), False),
    ]
    if spool.nozzle_temp > 0:
        fields += [("min_temp", temp(spool.nozzle_temp), False),
                   ("max_temp", temp(spool.nozzle_temp), False)]
    # Optional, the most useful first; dropped from the end. The spool ID
    # goes last: an NTAG213 often has no room for it next to the rest.
    if spool.spool_id > 0:
        fields.append(("spool_id", str(spool.spool_id), True))
    if spool.bed_temp > 0:
        fields += [("bed_max_temp", temp(spool.bed_temp), True),
                   ("bed_min_temp", temp(spool.bed_temp), True)]
    if spool.alpha is not None and 0 <= spool.alpha < 255:
        fields.append(("alpha", _json_string("%02X" % spool.alpha), True))
    if spool.diameter > 0:
        fields.append(("diameter", _number(spool.diameter), True))
    if spool.weight > 0:
        fields.append(("weight", str(spool.weight), True))
    skipped = []
    while True:
        text = "{" + ",".join('"%s":%s' % (k, v) for k, v, _ in fields) + "}"
        data = text.encode("utf-8")
        message = record_header(len(OPENSPOOL_MIME), len(data)) + len(data)
        if not capacity or tlv_size(message) <= capacity:
            return data, skipped
        if not fields or not fields[-1][2]:
            return None, skipped
        skipped.insert(0, fields[-1][0])
        fields.pop()


def openspool_json(spool, capacity):
    """(JSON bytes, names of the fields left out), or (None, ...) when even
    the required fields do not fit capacity bytes of TLV area."""
    data, skipped = _openspool_fitting(spool, capacity, False)
    if data is None or "spool_id" in skipped:
        numeric, numeric_skipped = _openspool_fitting(spool, capacity, True)
        if numeric is not None and (data is None or len(", ".join(numeric_skipped))
                                    < len(", ".join(skipped))):
            data, skipped = numeric, numeric_skipped
    return data, skipped


# OpenPrintTag (CBOR) -----------------------------------------------------------

MATERIAL_TYPES = (
    "PLA", "PETG", "TPU", "ABS", "ASA", "PC", "PCTG", "PP", "PA6", "PA11",
    "PA12", "PA66", "CPE", "TPE", "HIPS", "PHA", "PET", "PEI", "PBT", "PVB",
    "PVA", "PEKK", "PEEK", "BVOH", "TPC", "PPS", "PPSU", "PVC", "PEBA",
    "PVDF", "PPA", "PCL", "PES", "PMMA", "POM", "PPE", "PS", "PSU", "TPI",
    "SBS", "OBC", "EVA", "PA612",
)
AUX_SIZE = 32
AUX_SPOOL_ID = 65400


def _cbor_head(major, value):
    major <<= 5
    if value < 24:
        return bytes([major | value])
    if value <= 0xFF:
        return bytes([major | 24, value])
    if value <= 0xFFFF:
        return bytes([major | 25]) + struct.pack(">H", value)
    if value <= 0xFFFFFFFF:
        return bytes([major | 26]) + struct.pack(">I", value)
    return bytes([major | 27]) + struct.pack(">Q", value)


def _cbor(value):
    if isinstance(value, float):
        return b"\xFA" + struct.pack(">f", value)
    if isinstance(value, int):
        return _cbor_head(0, value)
    if isinstance(value, (bytes, bytearray)):
        return _cbor_head(2, len(value)) + bytes(value)
    data = str(value).encode("utf-8")
    return _cbor_head(3, len(data)) + data


def _cbor_map(pairs):
    out = bytearray(_cbor_head(5, len(pairs)))
    for key, value in pairs:
        out += _cbor(key) + _cbor(value)
    return bytes(out)


def _clip(text, limit):
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", "ignore")


def _main_section(spool):
    material = spool.material.upper()
    abbreviation = ""
    if material in MATERIAL_TYPES:
        mtype = MATERIAL_TYPES.index(material)
    else:
        # "PLA+", "PETG-CF": the base material as the type, the whole name
        # as the abbreviation.
        end = 0
        while end < len(material) and material[end].isalnum():
            end += 1
        base = material[:end]
        mtype = MATERIAL_TYPES.index(base) if base in MATERIAL_TYPES else -1
        if material:
            abbreviation = _clip(material, 7)
    pairs = [(8, 0)]                                 # FFF
    if mtype >= 0:
        pairs.append((9, mtype))
    if abbreviation:
        pairs.append((52, abbreviation))
    if spool.name:
        pairs.append((10, _clip(spool.name, 63)))
    if spool.brand:
        pairs.append((11, _clip(spool.brand, 31)))
    if spool.weight > 0:
        pairs.append((16, spool.weight))
    if spool.spool_weight > 0:
        pairs.append((18, spool.spool_weight))
    if spool.color:
        rgb = bytes.fromhex(spool.color)
        if spool.alpha is not None and 0 <= spool.alpha < 255:
            rgb += bytes([spool.alpha])
        pairs.append((19, rgb))
    if spool.density > 0:
        pairs.append((29, float(spool.density)))
    if spool.diameter > 0:
        pairs.append((30, float(spool.diameter)))
    if spool.nozzle_temp > 0:
        pairs += [(34, spool.nozzle_temp), (35, spool.nozzle_temp)]
    if spool.bed_temp > 0:
        pairs += [(37, spool.bed_temp), (38, spool.bed_temp)]
    return _cbor_map(pairs)


def _aux_section(spool):
    pairs = []
    if spool.used_weight > 0:
        pairs.append((0, spool.used_weight))
    if spool.spool_id > 0:
        pairs += [(2, "spoolman"), (AUX_SPOOL_ID, spool.spool_id)]
    return _cbor_map(pairs)


def openprinttag_payload(spool, capacity, area_start, block_size):
    """The record payload (meta, main, aux), filling the TLV area as the
    spec recommends, with aux on a block boundary; None when it does not fit."""
    mime_len = len(OPENPRINTTAG_MIME)
    payload_len = 0
    for length in range(capacity, 0, -1):
        if tlv_size(record_header(mime_len, length) + length) <= capacity:
            payload_len = length
            break
    main, aux = _main_section(spool), _aux_section(spool)
    aux_size = max(len(aux), AUX_SIZE)
    if payload_len < aux_size:
        return None
    message = record_header(mime_len, payload_len) + payload_len
    payload_start = area_start + (2 if message < 0xFF else 4) + record_header(mime_len, payload_len)
    aux_at = payload_len - aux_size
    if block_size > 1:
        aux_at -= (payload_start + aux_at) % block_size
    meta = _cbor_map([(2, aux_at)])
    if len(meta) + len(main) > aux_at:
        return None
    payload = bytearray(payload_len)
    payload[:len(meta)] = meta
    payload[len(meta):len(meta) + len(main)] = main
    payload[aux_at:aux_at + len(aux)] = aux
    return bytes(payload)


# Tags ----------------------------------------------------------------------------

def _data_area(tag):
    """The NDEF data area of an NTAG or ISO 15693 tag (after its capability
    container, up to the size it states), or None when the tag has no
    capability container (unformatted: plan() says so)."""
    m = tag.memory
    if tag.kind == KIND_TYPE2:
        if len(m) < 16 or m[12] != 0xE1:
            return None
        return m[16:16 + m[14] * 8]
    if len(m) < 8 or m[0] not in (0xE1, 0xE2):
        return None
    if m[2]:
        return m[4:m[2] * 8]
    return m[8:((m[6] << 8) | m[7]) * 8]


def blank(tag):
    """True when the tag holds nothing worth keeping: no data at all, or an
    empty NDEF message, with nothing after the terminator either. Data that
    no decoder recognizes is not blank."""
    area = _data_area(tag)
    if area is None:
        return all(b in (0x00, 0xFF) for b in tag.memory[16 if tag.kind == KIND_TYPE2 else 0:])
    i = 0
    while i < len(area):
        t = area[i]
        if t == 0x00:                       # NULL TLV
            i += 1
            continue
        if t == 0xFE:                       # terminator: the rest must be empty
            return all(b in (0x00, 0xFF) for b in area[i + 1:])
        if t not in (0x01, 0x02, 0x03) or i + 1 >= len(area):
            return all(b in (0x00, 0xFF) for b in area[i:])
        length, head = area[i + 1], 2
        if length == 0xFF:
            if i + 3 >= len(area):
                return False
            length, head = (area[i + 2] << 8) | area[i + 3], 4
        if t == 0x03 and length:
            return False                    # an NDEF message we did not decode
        i += head + length
    return True


def refusal(tag, decoded_format, force=False):
    """Why this tag must not be overwritten, or None. decoded_format is the
    format a decoder found on it (None for blank or unknown data). force lets
    vendor data on an NTAG or ISO 15693 tag (Elegoo, Anycubic, TigerTag, ...)
    be overwritten, and data no decoder recognizes; other tag kinds are
    still refused."""
    if tag.kind == KIND_MIFARE_CLASSIC:
        return ("This is a MIFARE Classic tag (Bambu Lab, Creality and Snapmaker spools use"
                " these); it is not written")
    if tag.kind == KIND_TYPE4:
        return "This is an ISO-DEP (Type 4) tag; it is not written"
    if tag.kind not in (KIND_TYPE2, KIND_TYPE5):
        return "This kind of tag cannot be written"
    if decoded_format and decoded_format not in OVERWRITABLE and not force:
        return ("This tag holds %s data; only blank, OpenSpool and OpenPrintTag tags are"
                " overwritten. Write with FORCE=1 to replace it (the %s data is lost)"
                % (decoded_format, decoded_format))
    if not decoded_format and not force and not blank(tag):
        return ("This tag holds data LaneTag for Klipper does not recognize; only blank,"
                " OpenSpool and OpenPrintTag tags are overwritten. Write with FORCE=1 to"
                " replace it (that data is lost)")
    return None


def replaces_vendor_data(decoded_format):
    """True when writing over decoded_format destroys vendor data: a forced
    write, which also clears the rest of the tag (see plan's wipe)."""
    return bool(decoded_format) and decoded_format not in OVERWRITABLE


class Plan(object):
    """What to write: data from unit `first` on (a unit is a page or a block
    of unit_size bytes), and what it is."""

    def __init__(self, first, data, unit_size, written, note):
        self.first = first
        self.data = data
        self.unit_size = unit_size
        self.written = written       # "OpenSpool" / "OpenPrintTag"
        self.note = note             # fields left out, or ""


def plan(tag, spool, fmt=FORMAT_AUTO, wipe=False):
    """A Plan for this tag, or raise WriteRefused. wipe zero-fills the rest of
    the data area after the NDEF message, so old vendor data (an Elegoo
    tag's, at page 16) is not left on the tag for its printer to read."""
    if tag.kind == KIND_TYPE2:
        return _plan_type2(tag, spool, fmt, wipe)
    if tag.kind == KIND_TYPE5:
        return _plan_type5(tag, spool, fmt, wipe)
    raise WriteRefused("This kind of tag cannot be written")


def _wiped(area, capacity):
    return area + b"\x00" * max(0, capacity - len(area))


def _plan_type2(tag, spool, fmt, wipe=False):
    m = tag.memory
    if len(m) < 16 or m[12] != 0xE1:
        raise WriteRefused(
            "This tag is not NDEF formatted (its capability container, page 3, starts %02X);"
            " format it with a phone app such as NFC Tools first" % (m[12] if len(m) > 12 else 0))
    if m[15] & 0x0F:
        raise WriteRefused("This tag is read-only (capability container access byte %02X)" % m[15])
    if m[10] or m[11]:
        raise WriteRefused("This tag has lock bits set (lock bytes %02X %02X)" % (m[10], m[11]))
    if fmt == FORMAT_OPENPRINTTAG:
        raise WriteRefused("OpenPrintTag is for ISO 15693 tags (ICODE SLIX2); this is an NTAG."
                           " Use OpenSpool for it")
    capacity = m[14] * 8
    data, skipped = openspool_json(spool, capacity)
    if data is None:
        raise WriteRefused("%s does not fit this tag's %d bytes, even without the optional"
                           " fields; use an NTAG215 or NTAG216" % (spool.title(), capacity))
    area = tlv_area(ndef_mime_message(OPENSPOOL_MIME, data), capacity)
    if wipe:
        area = _wiped(area, min(capacity, len(m) - 16))
    return Plan(4, area, 4, "OpenSpool", ", ".join(skipped))


def _type5_cc(memory):
    return bytes([0xE1, 0x40, memory // 8, 0x01])


def _plan_type5(tag, spool, fmt, wipe=False):
    m = tag.memory
    block = tag.block_size or 4
    if len(m) < 8 or block not in (4, 8):
        raise WriteRefused("This ISO 15693 tag's memory could not be read (%d bytes, block"
                           " size %d)" % (len(m), block))
    has_cc = m[0] in (0xE1, 0xE2)
    if has_cc:
        if m[1] & 0x03:
            raise WriteRefused("This tag is read-only (capability container %02X %02X)"
                               % (m[0], m[1]))
        cc_len = 4 if m[2] else 8
        memory = m[2] * 8 if m[2] else ((m[6] << 8) | m[7]) * 8
        memory = min(memory, len(m))
        image = bytearray(m[:cc_len])
    else:
        memory = min(len(m), MAX_CC4_MEMORY)
        cc_len = 4
        image = bytearray(_type5_cc(memory))
    if memory <= cc_len + 16:
        raise WriteRefused("This tag is too small (%d bytes)" % memory)
    capacity = memory - cc_len
    skipped = []
    if fmt != FORMAT_OPENSPOOL:
        payload = openprinttag_payload(spool, capacity, cc_len, block)
        if payload is None:
            raise WriteRefused("%s does not fit this tag's %d bytes as OpenPrintTag"
                               % (spool.title(), capacity))
        message = ndef_mime_message(OPENPRINTTAG_MIME, payload)
        written = "OpenPrintTag"
    else:
        data, skipped = openspool_json(spool, capacity)
        if data is None:
            raise WriteRefused("%s does not fit this tag's %d bytes" % (spool.title(), capacity))
        message = ndef_mime_message(OPENSPOOL_MIME, data)
        written = "OpenSpool"
    area = tlv_area(message, capacity)
    if wipe:
        area = _wiped(area, capacity)
    first = 0
    if has_cc and cc_len % block == 0:
        # A capability container already there stays (its block may be locked).
        first = cc_len // block
        image = bytearray()
    image += area
    return Plan(first, bytes(image), block, written, ", ".join(skipped))


def write_tag(session, tag, p):
    """Write a Plan to the selected card; raise WriteFailed. The first unit
    (the NDEF TLV's start) goes last, so a tag pulled away half way keeps
    reading as empty rather than as a cut-off message."""
    data = bytes(p.data)
    pad = (-len(data)) % p.unit_size
    data += b"\x00" * pad
    units = [data[i:i + p.unit_size] for i in range(0, len(data), p.unit_size)]
    order = list(range(1, len(units))) + [0]
    write = session.type2_write if tag.kind == KIND_TYPE2 else session.iso15693_write
    for index in order:
        ok = None
        for _attempt in range(3):
            ok = write(p.first + index, units[index])
            if ok:
                break
            if ok is None:
                raise WriteFailed("this reader cannot write tags")
            if tag.kind == KIND_TYPE2 and not session.reselect():
                raise WriteFailed("the tag left the reader")
        if not ok:
            raise WriteFailed("the tag did not accept unit %d" % (p.first + index))
    return len(data)
