import asyncio
import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from lanetag_link import scans, spoolman
from tests.test_scans import openspool_tag

UID = "04112233445566"


def make_spoolman():
    spools = {
        27: {"id": 27, "spool_weight": 200, "initial_weight": 1000, "used_weight": 100,
             "remaining_weight": 900, "extra": {"card_uids": json.dumps(UID)},
             "filament": {"material": "PLA", "name": "Silk", "color_hex": "F0B323",
                          "vendor": {"name": "Sunlu"}}},
    }
    measured = []

    async def info(request):
        return web.json_response({"version": "0.27.0"})

    async def all_spools(request):
        return web.json_response(list(spools.values()))

    async def one(request):
        s = spools.get(int(request.match_info["id"]))
        return web.json_response(s) if s else web.json_response({"message": "no"}, status=404)

    async def measure(request):
        s = spools[int(request.match_info["id"])]
        w = (await request.json())["weight"]
        measured.append(w)
        s["remaining_weight"] = w - s["spool_weight"]
        s["used_weight"] = s["initial_weight"] - s["remaining_weight"]
        return web.json_response(s)

    async def patch(request):
        s = spools[int(request.match_info["id"])]
        body = await request.json()
        s.update(body)
        if "used_weight" in body:
            s["remaining_weight"] = s["initial_weight"] - s["used_weight"]
        return web.json_response(s)

    app = web.Application()
    app.router.add_get("/api/v1/info", info)
    app.router.add_get("/api/v1/spool", all_spools)
    app.router.add_get("/api/v1/spool/{id}", one)
    app.router.add_put("/api/v1/spool/{id}/measure", measure)
    app.router.add_patch("/api/v1/spool/{id}", patch)
    return app, measured


@pytest.fixture
async def fake():
    app, measured = make_spoolman()
    server = TestServer(app)
    await server.start_server()
    async with aiohttp.ClientSession() as session:
        yield session, f"http://127.0.0.1:{server.port}", measured
    await server.close()


def test_clean_url():
    assert spoolman.clean_url("192.168.1.206") == "http://192.168.1.206:7912"
    assert spoolman.clean_url("http://192.168.1.206:7912/") == "http://192.168.1.206:7912"
    assert spoolman.clean_url("https://spool.example") == "https://spool.example:7912"
    with pytest.raises(spoolman.SpoolmanError):
        spoolman.clean_url("http://192.168.1.206:7912/api/v1")
    with pytest.raises(spoolman.SpoolmanError):
        spoolman.clean_url("")


async def test_find_by_uid_and_measure(fake):
    session, url, measured = fake
    s = spoolman.Spoolman(session, url)
    assert (await s.info())["version"] == "0.27.0"
    spool = await s.find_spool_by_uid("04:11:22:33:44:55:66")
    assert spool["id"] == 27
    assert spoolman.spool_summary(spool)["title"] == "Sunlu PLA Silk"
    after = await s.measure(27, 700)
    assert measured == [700] and after["remaining_weight"] == 500


async def _settle(hub):
    for _ in range(100):
        if not hub._tasks:
            return
        await asyncio.sleep(0.01)


async def test_scan_then_settled_weight_goes_to_its_spool(fake):
    session, url, measured = fake
    hub = scans.ScanHub(session, lambda pid: None)
    hub.set_spoolman(url)
    entry = hub.on_tag(openspool_tag(), "PN532")
    await _settle(hub)
    assert entry["spool"]["id"] == 27  # found by the tag's UID
    hub.on_scale({"state": "connected", "grams": 30, "settled": True, "moves": 1})  # a hand
    hub.on_scale({"state": "connected", "grams": 702, "settled": False, "moves": 2})  # moving
    await _settle(hub)
    assert measured == []
    hub.on_scale({"state": "connected", "grams": 702, "settled": True, "moves": 2})
    await _settle(hub)
    assert measured == [702]
    assert entry["weight"]["ok"] and "502 g of filament left" in entry["weight"]["message"]
    hub.on_scale({"state": "connected", "grams": 703, "settled": True, "moves": 2})  # 1 g: not again
    await _settle(hub)
    assert measured == [702]


async def test_spool_left_on_the_pan_is_not_the_next_scan(fake):
    session, url, measured = fake
    hub = scans.ScanHub(session, lambda pid: None)
    hub.set_spoolman(url)
    hub.on_tag(openspool_tag(), "PN532")
    await _settle(hub)
    hub.on_scale({"state": "connected", "grams": 702, "settled": True, "moves": 2})
    await _settle(hub)
    hub.on_tag(openspool_tag(), "PN532")
    await _settle(hub)
    hub.on_scale({"state": "connected", "grams": 702, "settled": True, "moves": 2})
    await _settle(hub)
    assert measured == [702]
    hub.on_scale({"state": "connected", "grams": 650, "settled": True, "moves": 3})  # lifted and set down
    await _settle(hub)
    assert measured == [702, 650]


async def test_unknown_tag_is_noted_and_never_weighed(fake):
    session, url, measured = fake
    hub = scans.ScanHub(session, lambda pid: None)
    hub.set_spoolman(url)
    tag = openspool_tag()
    tag.uid = b"\x04\x99\x99\x99\x99\x99\x99"
    entry = hub.on_tag(tag, "PN532")
    await _settle(hub)
    assert entry["spool"] is None and entry["spoolman_note"] == "not in Spoolman"
    hub.on_scale({"state": "connected", "grams": 702, "settled": True, "moves": 2})
    await _settle(hub)
    assert measured == []
    with pytest.raises(ValueError, match="no Spoolman spool"):
        await hub.weigh(entry["id"])


async def test_manual_weigh(fake):
    session, url, measured = fake
    hub = scans.ScanHub(session, lambda pid: None)
    hub.set_spoolman(url)
    hub.configure_scale({"auto_send": False})
    entry = hub.on_tag(openspool_tag(), "PN532")
    await _settle(hub)
    hub.on_scale({"state": "connected", "grams": 702, "settled": False, "moves": 2})
    with pytest.raises(ValueError, match="not settled"):
        await hub.weigh(entry["id"])
    hub.on_scale({"state": "connected", "grams": 702, "settled": True, "moves": 2})
    await _settle(hub)
    assert measured == []  # auto_send off
    await hub.weigh(entry["id"])
    assert measured == [702]


async def test_candidates_from_printers_and_discovery(fake, monkeypatch):
    session, url, _ = fake

    async def fake_result(self, method, path, **kw):
        if self.base.startswith("http://10.0.0.1:"):
            return {"config": {"spoolman": {"server": "http://192.168.1.206:7912"}}}
        if self.base.startswith("http://10.0.0.2:"):
            return {"config": {"spoolman": {"server": "http://192.168.1.206:7912/"}}}
        return {"config": {}}

    monkeypatch.setattr(spoolman.Moonraker, "result", fake_result)
    printers = [{"id": "a", "host": "10.0.0.1", "kind": "moonraker", "name": "AD5X-1"},
                {"id": "b", "host": "10.0.0.2", "kind": "moonraker", "name": "C5"},
                {"id": "c", "host": "10.0.0.3", "kind": "moonraker", "name": "T1"}]
    found = [{"host": "192.168.1.96", "kind": "spoolman"}]
    c = await spoolman.candidates(session, printers, found)
    assert c[0] == {"url": "http://192.168.1.206:7912", "sources": ["AD5X-1", "C5"]}
    assert c[1] == {"url": "http://192.168.1.96:7912", "sources": ["found on the network"]}


async def test_undo_puts_back_the_amount_before_the_scan(fake):
    session, url, measured = fake
    hub = scans.ScanHub(session, lambda pid: None)
    hub.set_spoolman(url)
    entry = hub.on_tag(openspool_tag(), "PN532")
    await _settle(hub)
    assert entry["spool"]["remaining_weight"] == 900
    hub.on_scale({"state": "connected", "grams": 500, "settled": True, "moves": 2})  # the wrong spool
    await _settle(hub)
    hub.on_scale({"state": "connected", "grams": 450, "settled": True, "moves": 3})
    await _settle(hub)
    assert measured == [500, 450] and entry["weight"]["can_undo"]
    await hub.undo_weight(entry["id"])
    assert entry["spool"]["remaining_weight"] == 900
    assert entry["weight"]["undone"] and not entry["weight"]["can_undo"]
    with pytest.raises(ValueError, match="no weight"):
        await hub.undo_weight(entry["id"])


async def test_page_only_sends_nothing(fake):
    session, url, measured = fake
    sent = []

    class Plugin:
        async def call(self, endpoint, body=None, method="POST"):
            sent.append(endpoint)
            return {"accepted": True, "id": "x"}

    hub = scans.ScanHub(session, lambda pid: Plugin())
    hub.set_spoolman(url)
    hub.target = {"printer": "page", "slot": 0}
    entry = hub.on_tag(openspool_tag(), "PN532")
    await _settle(hub)
    assert entry["page_only"] and entry["spool"] is None and sent == []
    hub.on_scale({"state": "connected", "grams": 702, "settled": True, "moves": 2})
    await _settle(hub)
    assert measured == []
    with pytest.raises(ValueError, match="test scans"):
        await hub.weigh(entry["id"])
