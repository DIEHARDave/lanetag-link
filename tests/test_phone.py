"""A phone as the reader: Web NFC records in, the scan path out; and the
OpenSpool record a phone writes for a spool."""

import base64
import json

import pytest

from lanetag_link import phone
from lanetag_link.vendor.lanetag import decoders
from lanetag_link.vendor.lanetag.decoders import ndef

from .test_pairing import FROM_PEG, client, pair  # noqa: F401  (fixture)

OPENSPOOL = {"protocol": "openspool", "version": "1.0", "type": "PLA", "color_hex": "FF8800",
             "brand": "Elegoo", "min_temp": "190", "max_temp": "220", "spool_id": "42"}


def b64(data):
    return base64.b64encode(data).decode("ascii")


def openspool_records():
    return [{"recordType": "mime", "mediaType": "application/json",
             "data": b64(json.dumps(OPENSPOOL).encode())}]


def test_records_become_the_tag_message():
    msg = phone.ndef_message(openspool_records() + [
        {"recordType": "text", "lang": "en", "encoding": "utf-8", "data": b64(b"hello")},
        {"recordType": "url", "data": b64(b"https://example.com/spool/7")},
        {"recordType": "empty"}])
    recs = ndef.parse_records(msg)
    assert len(recs) == 3
    assert recs[0].type == b"application/json" and json.loads(recs[0].payload)["brand"] == "Elegoo"
    assert recs[1].type == b"T" and recs[1].payload.endswith(b"hello")
    assert recs[2].type == b"U" and recs[2].payload == b"\x04example.com/spool/7"   # https://


def test_a_phone_scan_decodes_like_a_reader_scan():
    tag = phone.phone_tag({"serial": "04:a2:3b:11:22:33:80", "records": openspool_records()})
    assert tag.uid_hex.upper() == "04A23B11223380" and tag.reader == phone.READER
    filament, _ = decoders.decode(tag)
    assert filament is not None and filament.material == "PLA" and filament.spool_id == 42


def test_bad_input_is_refused():
    for body in ({"serial": "xyz1"}, {"serial": "04", "records": "nope"},
                 {"serial": "04", "records": [{"recordType": "mime", "data": "%%%"}]},
                 {"serial": "04", "records": [{"recordType": "text"}] * 40}):
        with pytest.raises(phone.PhoneError):
            phone.phone_tag(body)


SPOOL = {"id": 7, "used_weight": 100, "initial_weight": 1000,
         "filament": {"material": "PETG", "name": "Galaxy Black", "color_hex": "202020", "density": 1.27,
                      "diameter": 1.75, "weight": 1000, "settings_extruder_temp": 240, "settings_bed_temp": 80,
                      "vendor": {"name": "Sunlu"}}}


def test_the_written_record_reads_back_as_the_spool():
    out = phone.spool_records(SPOOL)
    tag = phone.phone_tag({"serial": "04112233445566", "records": out["records"]})
    filament, _ = decoders.decode(tag)
    assert filament.material == "PETG" and filament.spool_id == 7
    # An NTAG213 (144 bytes) gets the short form, and says what it left out
    small = phone.spool_records(SPOOL, 144)
    assert small["bytes"] < out["bytes"] and small["skipped"]
    with pytest.raises(phone.PhoneError):
        phone.spool_records(SPOOL, 100)


async def test_phone_routes_for_a_paired_page(client):  # noqa: F811
    _, got = await pair(client)
    auth = {**FROM_PEG, "Authorization": "Bearer " + got["token"]}
    r = await client.post("/api/phone/scan", headers=auth,
                          json={"serial": "04a23b11223380", "records": openspool_records()})
    assert r.status == 200
    entry = await r.json()
    assert entry["reader"] == phone.READER
    scans = await (await client.get("/api/scans", headers=auth)).json()
    assert scans["scans"][0]["id"] == entry["id"]
    # Unpaired pages can't scan; without Spoolman there is nothing to write
    assert (await client.post("/api/phone/scan", headers=FROM_PEG, json={"serial": "04"})).status == 401
    assert (await client.get("/api/phone/tag/7", headers=auth)).status == 409
