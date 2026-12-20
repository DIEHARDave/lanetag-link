"""A phone as the reader: Pegboard Online on an Android phone (Chrome's Web
NFC, https pages only) reads a tag and hands it to Link, and writes the tag
Link prepares for a Spoolman spool.

Web NFC gives the tag's serial number and its NDEF records, not the tag's
memory, so a phone scan becomes a Type 4 style Tag with the NDEF message
rebuilt from those records: the decoders and the printer plugin read it like
any other NDEF tag (OpenSpool, OpenPrintTag, Spoolman links, ...). MIFARE
Classic tags (Bambu, Creality, ...) have no NDEF: only their serial number
comes through, which still finds a spool whose card_uids list it.
"""

import base64
import binascii
import json
import re
from typing import Any, Dict, List, Optional

from .vendor.lanetag import tag_writer
from .vendor.lanetag.tag import KIND_TYPE4, TECH_ISO14443A, Tag

READER = "Phone (Pegboard)"
MAX_RECORDS = 16
MAX_PAYLOAD = 8192
# What a phone writes: the NDEF room of a common tag. NTAG215/216 take the
# full OpenSpool record; an NTAG213 (144 bytes) gets the short form.
CAPACITY_DEFAULT = 480
CAPACITY_MIN = 100
CAPACITY_MAX = 8000

# URI prefixes (NFC Forum URI RTD), longest first
_URI_PREFIXES = [(p, i) for i, p in sorted(enumerate([
    "", "http://www.", "https://www.", "http://", "https://", "tel:", "mailto:",
    "ftp://anonymous:anonymous@", "ftp://ftp.", "ftps://", "sftp://", "smb://", "nfs://",
    "ftp://", "dav://", "news:", "telnet://", "imap:", "rtsp://", "urn:", "pop:", "sip:",
    "sips:", "tftp:", "btspp://", "btl2cap://", "btgoep://", "tcpobex://", "irdaobex://",
    "file://", "urn:epc:id:", "urn:epc:tag:", "urn:epc:pat:", "urn:epc:raw:", "urn:epc:",
    "urn:nfc:"]), key=lambda x: -len(x[1])) if p]


class PhoneError(ValueError):
    pass


def _record(tnf: int, rtype: bytes, payload: bytes, rid: bytes, first: bool, last: bool) -> bytes:
    short = len(payload) < 256
    head = (0x80 if first else 0) | (0x40 if last else 0) | (0x10 if short else 0) | (0x08 if rid else 0) | tnf
    out = bytes([head, len(rtype)]) + (bytes([len(payload)]) if short else len(payload).to_bytes(4, "big"))
    if rid:
        out += bytes([len(rid)])
    return out + rtype + rid + payload


def _uri_payload(uri: str) -> bytes:
    for prefix, code in _URI_PREFIXES:
        if uri.startswith(prefix):
            return bytes([code]) + uri[len(prefix):].encode("utf-8")
    return b"\x00" + uri.encode("utf-8")


def _data(rec: Dict[str, Any]) -> bytes:
    raw = rec.get("data") or ""
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise PhoneError("record data must be base64")
    if len(data) > MAX_PAYLOAD:
        raise PhoneError("record too large")
    return data


def ndef_message(records: List[Dict[str, Any]]) -> bytes:
    """The NDEF message for Web NFC's records ({recordType, mediaType,
    encoding, lang, id, data: base64}), as the tag holds it."""
    if not isinstance(records, list) or len(records) > MAX_RECORDS:
        raise PhoneError("records must be a list (at most %d)" % MAX_RECORDS)
    parts = []
    usable = [r for r in records if isinstance(r, dict) and r.get("recordType") != "empty"]
    for i, rec in enumerate(usable):
        kind = str(rec.get("recordType") or "")
        rid = str(rec.get("id") or "").encode("utf-8")[:255]
        data = _data(rec)
        if kind == "mime":
            mtype = str(rec.get("mediaType") or "application/octet-stream").split(";")[0].strip()
            tnf, rtype, payload = 2, mtype.encode("ascii", "ignore"), data
        elif kind == "text":
            enc = str(rec.get("encoding") or "utf-8").lower()
            lang = str(rec.get("lang") or "en").encode("ascii", "ignore")[:63]
            status = (0x80 if enc in ("utf-16", "utf-16be", "utf-16le") else 0) | len(lang)
            tnf, rtype, payload = 1, b"T", bytes([status]) + lang + data
        elif kind == "url":
            tnf, rtype, payload = 1, b"U", _uri_payload(data.decode("utf-8", "replace"))
        elif kind == "absolute-url":
            tnf, rtype, payload = 3, data, b""
        elif kind == "smart-poster":
            tnf, rtype, payload = 1, b"Sp", data
        elif kind == "unknown":
            tnf, rtype, payload = 5, b"", data
        elif re.fullmatch(r"[A-Za-z0-9.\-]+:[^\s]+", kind):      # external type
            tnf, rtype, payload = 4, kind.encode("ascii", "ignore"), data
        elif kind.startswith(":"):                                # local type (inside a record)
            tnf, rtype, payload = 1, kind[1:].encode("ascii", "ignore"), data
        else:
            tnf, rtype, payload = 1, kind.encode("ascii", "ignore")[:255], data
        parts.append(_record(tnf, rtype[:255], payload, rid, i == 0, i == len(usable) - 1))
    return b"".join(parts)


def phone_tag(body: Dict[str, Any]) -> Tag:
    """A Tag from Pegboard's phone scan: {"serial": "04:a2:..", "records": [...]}."""
    serial = re.sub(r"[^0-9A-Fa-f]", "", str(body.get("serial") or ""))
    if len(serial) % 2 or len(serial) > 20:
        raise PhoneError("serial must be the tag's serial number in hex")
    tag = Tag(bytes.fromhex(serial), TECH_ISO14443A, KIND_TYPE4, reader=READER)
    message = ndef_message(body.get("records") or [])
    tag.ndef = message or None
    return tag


def spool_records(spool: Dict[str, Any], capacity: Optional[int] = None) -> Dict[str, Any]:
    """What the phone writes for a Spoolman spool: one OpenSpool record (the
    same JSON a Station or LaneTag for Klipper writes), sized for the tag."""
    cap = int(capacity or CAPACITY_DEFAULT)
    cap = max(CAPACITY_MIN, min(CAPACITY_MAX, cap))
    data, skipped = tag_writer.openspool_json(tag_writer.SpoolData.from_spoolman(spool), cap)
    if data is None:
        raise PhoneError("the spool does not fit on a tag that small")
    if isinstance(data, str):
        data = data.encode("utf-8")
    json.loads(data)  # it is JSON
    return {"records": [{"recordType": "mime", "mediaType": tag_writer.OPENSPOOL_MIME.decode("ascii"),
                         "data": base64.b64encode(data).decode("ascii")}],
            "skipped": list(skipped), "bytes": len(data), "spool_id": spool.get("id")}
