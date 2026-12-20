import asyncio
import json
import threading

import pytest

from lanetag_link import readers, scans
from lanetag_link.moonraker import MoonrakerError
from lanetag_link.vendor.lanetag import remote
from lanetag_link.vendor.lanetag.readers.base import ReaderError
from lanetag_link.vendor.lanetag.tag import Tag

UID = b"\x04\x11\x22\x33\x44\x55\x66"


def type2_tag(message):
    """NTAG215-sized memory with one NDEF message (as lanetag-klipper's tests build it)."""
    pages = 135
    memory = bytearray(pages * 4)
    memory[0:7] = UID[:3] + b"\x88" + UID[3:6]
    memory[12:16] = bytes([0xE1, 0x10, (pages - 4) * 4 // 8, 0x00])
    data = bytes([0x03, len(message)]) + message + b"\xfe"
    memory[16:16 + len(data)] = data
    return Tag(UID, "iso14443a", "type2", bytes(memory), atqa=b"\x00\x44", sak=0x00)


def mime_record(mime, payload):
    return bytes([0xD2, len(mime), len(payload)]) + mime.encode() + payload


def openspool_tag():
    body = json.dumps({"protocol": "openspool", "version": "1.0", "type": "PETG",
                       "color_hex": "#FF8800", "brand": "Generic"}).encode()
    return type2_tag(mime_record("application/json", body))


# --- the scan body is what lanetag-klipper's own parser expects --------------

def test_type2_round_trip():
    tag = openspool_tag()
    body = scans.tag_to_json(tag, "PN532 on COM3", slot=2)
    back = remote.tag_from_json(json.loads(json.dumps(body)))
    assert back.uid == tag.uid and back.kind == "type2" and back.memory == tag.memory
    assert back.sak == 0 and back.atqa == b"\x00\x44"
    assert body["slot"] == 2 and body["reader"].startswith("LaneTag Link")


def test_mifare_round_trip_keeps_sector_keys():
    tag = Tag(b"\x01\x02\x03\x04", "iso14443a", "mifare_classic", bytes(1024), sak=0x08)
    tag.sector_keys = {0: "Bambu", 1: "Bambu", 5: "default"}
    back = remote.tag_from_json(scans.tag_to_json(tag, "r"))
    assert back.sector_keys == {0: "Bambu", 1: "Bambu", 5: "default"}
    assert back.sectors_read == {0, 1, 5}


def test_type4_round_trip_sends_ndef():
    tag = Tag(b"\x01\x02\x03\x04\x05\x06\x07", "iso14443a", "type4", b"", sak=0x20)
    tag.ndef = b"\xd1\x01\x04T\x02enX"
    back = remote.tag_from_json(scans.tag_to_json(tag, "r"))
    assert back.ndef == tag.ndef


def test_no_slot_means_prompt():
    assert "slot" not in scans.tag_to_json(openspool_tag(), "r")


def test_summarize_decodes_locally():
    s = scans.summarize(openspool_tag())
    assert s["filament"]["material"] == "PETG"
    assert s["filament"]["color"] == "FF8800"
    assert s["filament"]["format"] == "OpenSpool"
    assert "PETG" in s["title"]


def test_summarize_skips_incomplete():
    tag = openspool_tag()
    tag.incomplete = True
    assert scans.summarize(tag)["filament"] is None


# --- sending to a printer -----------------------------------------------------

class FakePlugin:
    def __init__(self, outcomes=None, accept=True, fail=None):
        self.calls = []
        self.accept = accept
        self.fail = fail
        self.outcomes = list(outcomes or [])

    async def call(self, endpoint, body=None, method="POST"):
        self.calls.append((endpoint, body))
        if self.fail:
            raise MoonrakerError(self.fail, 0)
        if not self.accept:
            return {"accepted": False, "outcome": "incomplete"}
        return {"accepted": True, "id": "abc"}

    async def remote(self):
        return self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]


async def _settle(hub):
    for _ in range(50):
        if not hub._tasks:
            return
        await asyncio.sleep(0.01)


async def test_scan_goes_to_target_and_waits_for_its_outcome(monkeypatch):
    monkeypatch.setattr(scans, "OUTCOME_POLL", 0.001)
    plugin = FakePlugin(outcomes=[{"id": "old", "outcome": "prompt"},
                                  {"id": "abc", "outcome": "assigned", "message": "Slot 2 is PETG"}])
    hub = scans.ScanHub(None, lambda pid: plugin)
    hub.target = {"printer": "p1", "slot": 2}
    q = hub.listen()
    entry = hub.on_tag(openspool_tag(), "PN532")
    await _settle(hub)
    assert plugin.calls[0][0] == "scan" and plugin.calls[0][1]["slot"] == 2
    assert entry["sent"]["outcome"] == "assigned" and entry["sent"]["message"] == "Slot 2 is PETG"
    assert q.qsize() >= 2  # the scan, then its outcome


async def test_no_target_no_send():
    plugin = FakePlugin()
    hub = scans.ScanHub(None, lambda pid: plugin)
    entry = hub.on_tag(openspool_tag(), "PN532")
    await _settle(hub)
    assert plugin.calls == [] and entry["sent"] is None


async def test_printer_error_is_kept_on_the_scan():
    plugin = FakePlugin(fail="no answer from http://10.0.0.5:7125")
    hub = scans.ScanHub(None, lambda pid: plugin)
    hub.target = {"printer": "p1", "slot": 0}
    entry = hub.on_tag(openspool_tag(), "PN532")
    await _settle(hub)
    assert entry["sent"]["state"] == "failed" and "no answer" in entry["sent"]["message"]


async def test_history_is_capped():
    hub = scans.ScanHub(None, lambda pid: None)
    for _ in range(scans.HISTORY + 5):
        hub.on_tag(openspool_tag(), "r")
    assert len(hub.scans) == scans.HISTORY and hub.scans[0]["id"] > hub.scans[-1]["id"]


# --- the reader thread ----------------------------------------------------------

class FakeReader:
    """Fails to open once, then returns one tag, then breaks."""
    opens = 0

    def __init__(self, path, keysets_for_uid=None):
        self.path = path
        self.polls = 0

    def open(self):
        FakeReader.opens += 1
        if FakeReader.opens == 1:
            raise ReaderError("PN532 did not acknowledge")

    def close(self):
        pass

    def describe(self):
        return "Fake PN532 on " + self.path

    def poll(self):
        self.polls += 1
        if self.polls == 1:
            return openspool_tag()
        return None


async def test_reader_service_retries_then_reads(monkeypatch):
    monkeypatch.setattr(readers, "RETRY_INTERVAL", 0.01)
    monkeypatch.setattr(readers, "POLL_INTERVAL", 0.01)
    FakeReader.opens = 0
    got = []
    states = []
    loop = asyncio.get_running_loop()
    svc = readers.ReaderService(loop, lambda tag, name: got.append((tag.uid, name)),
                                lambda: states.append(svc.state), opener=FakeReader)
    svc.open("COM9")
    for _ in range(100):
        if got:
            break
        await asyncio.sleep(0.01)
    await asyncio.to_thread(svc.close)
    assert got == [(UID, "Fake PN532 on COM9")]
    assert "reconnecting" in states and "connected" in states
    assert svc.state == "closed"


def test_match_port_follows_the_device():
    saved = {"path": "/dev/cu.usbmodem1101", "vid": "303a", "pid": "1001", "serial": "AB:CD"}
    ports = [{"path": "/dev/cu.usbmodem2201", "vid": "303a", "pid": "1001", "serial": "AB:CD"},
             {"path": "/dev/cu.usbmodem1101", "vid": "1a86", "pid": "7523", "serial": ""}]
    assert readers.match_port(saved, ports) == "/dev/cu.usbmodem2201"
    assert readers.match_port({"path": "COM3", "serial": ""}, [{"path": "COM3", "vid": "", "pid": "", "serial": ""}]) == "COM3"
    assert readers.match_port({}, ports) is None


def test_find_reader_tries_bridges_first():
    tried = []

    class Probe:
        def __init__(self, path, keysets_for_uid=None):
            self.path = path

        def open(self):
            tried.append(self.path)
            if self.path != "B":
                raise ReaderError("no")

        def close(self):
            pass

        def describe(self):
            return "LaneTag Bridge on " + self.path

    ports = [{"path": "A", "bridge": False, "probe": True},
             {"path": "B", "bridge": True, "probe": True},
             {"path": "C", "bridge": False, "probe": False}]
    found = readers.find_reader(ports, opener=Probe)
    assert tried == ["B"] and found["name"] == "LaneTag Bridge on B"
