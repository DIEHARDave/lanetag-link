import base64

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from lanetag_link import stations as st
from lanetag_link.store import Store
from lanetag_link.web import make_app

PORT = 7140
HOST = {"Host": f"localhost:{PORT}"}


def fake_station(password=""):
    """Answers like LaneTag Station Wi-Fi's web API (src/web.cpp)."""
    calls = []
    state = {"active": 0, "slot": 0}

    def authorized(request):
        if not password:
            return True
        want = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()
        return request.headers.get("Authorization") == want

    async def status(request):
        if not authorized(request):
            return web.Response(status=401, headers={"WWW-Authenticate": 'Basic realm="LaneTag"'})
        return web.json_response({
            "device": "lanetag-c3", "version": "0.9.0", "product": "LaneTag Station Wi-Fi",
            "reader": {"ok": True, "name": "PN532 I2C", "error": ""}, "active": state["active"],
            "printers": [{"name": "AD5X-1", "host": "192.168.1.198", "method": "ff_nfc", "model": "ad5x", "slot": state["slot"]},
                         {"name": "Bambu", "host": "192.168.1.50", "method": "bambu", "model": "bambu", "slot": 1, "unit": 1}],
            "scan": {"id": 7, "age": 3, "uid": "04A1B2C3D4E5F6", "kind": "type2", "describe": "NTAG215",
                     "printer": 0, "waiting": True, "ok": True, "status": "AD5X-1 asks for the slot",
                     "filament": {"format": "OpenSpool", "title": "Generic PETG", "material": "PETG", "color": "FF8800"}},
            "scale": {"enabled": True, "source": "bluetooth", "state": "connected", "grams": 812, "settled": True,
                      "can_tare": True, "can_undo": False}})

    async def slots(request):
        if not authorized(request):
            return web.Response(status=401)
        calls.append(("slots", request.query.get("printer")))
        return web.json_response({"ok": True, "slots": [{"slot": 1, "label": "Slot 1", "material": "PLA", "color": "FFFFFF", "loaded": True}]})

    async def action(request):
        if not authorized(request):
            return web.Response(status=401)
        body = await request.json()
        calls.append((request.match_info["a"], body))
        if request.match_info["a"] == "fixed_slot":
            state["slot"] = body["slot"]
        if request.match_info["a"] == "active":
            state["active"] = body["printer"]
        return web.json_response({"ok": True, "message": "done"})

    app = web.Application()
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/slots", slots)
    app.router.add_post("/api/{a}", action)
    return app, calls


@pytest.fixture
async def client(tmp_path):
    app = make_app(Store(tmp_path), PORT, open_reader=False)
    async with TestClient(TestServer(app)) as c:
        yield c


async def _add(client, server, **kw):
    return await client.post("/api/stations", headers=HOST, json={"host": f"127.0.0.1:{server.port}", **kw})


def test_clean_host():
    assert st.clean_host("http://192.168.1.156/") == "192.168.1.156"
    assert st.clean_host("LaneTag-C3.local") == "lanetag-c3.local"
    assert st.clean_host("192.168.1.156:8080") == "192.168.1.156:8080"
    for bad in ("", "192.168.1.156:x", "a b", "evil.example/path"):
        with pytest.raises(ValueError):
            st.clean_host(bad)


async def test_add_station_and_use_its_scan_tab(client):
    app, calls = fake_station()
    server = TestServer(app)
    await server.start_server()
    try:
        r = await _add(client, server)
        assert r.status == 200
        sid = (await r.json())["station"]["id"]
        assert (await r.json())["station"]["name"] == "lanetag-c3"  # its own name
        status = await (await client.get(f"/api/stations/{sid}/status", headers=HOST)).json()
        assert status["scan"]["filament"]["material"] == "PETG" and status["printers"][1]["method"] == "bambu"
        r = await client.get(f"/api/stations/{sid}/slots?printer=0", headers=HOST)
        assert (await r.json())["slots"][0]["label"] == "Slot 1" and calls[-1] == ("slots", "0")
        for action, body in (("assign", {"printer": 0, "slot": 1}), ("fixed_slot", {"printer": 0, "slot": 2}),
                             ("active", {"printer": 1}), ("rescan", {}), ("clear", {}), ("scale", {"send": True})):
            r = await client.post(f"/api/stations/{sid}/{action}", headers=HOST, json=body)
            assert r.status == 200, action
            assert calls[-1] == (action, body)
        status = await (await client.get(f"/api/stations/{sid}/status", headers=HOST)).json()
        assert status["printers"][0]["slot"] == 2
    finally:
        await server.close()


async def test_only_scan_tab_actions_pass(client):
    app, calls = fake_station()
    server = TestServer(app)
    await server.start_server()
    try:
        sid = (await (await _add(client, server)).json())["station"]["id"]
        n = len(calls)
        for action, body in (("config", {"printers": []}), ("restart", {}), ("ota", {"url": "x"}),
                             ("write", {"wipe": True}), ("scale", {"settings": {"scale": "off"}})):
            r = await client.post(f"/api/stations/{sid}/{action}", headers=HOST, json=body)
            assert r.status == 403, action
        assert len(calls) == n
    finally:
        await server.close()


async def test_page_password(client, tmp_path):
    app, _ = fake_station(password="s3cret")
    server = TestServer(app)
    await server.start_server()
    try:
        r = await _add(client, server)
        assert r.status == 409 and "password" in (await r.json())["error"]
        r = await _add(client, server, password="s3cret")
        st_ = (await r.json())["station"]
        assert r.status == 200 and st_["password_set"] and "password" not in st_
        r = await client.get(f"/api/stations/{st_['id']}/status", headers=HOST)
        assert r.status == 200
        assert "s3cret" not in (tmp_path / "config.json").read_text()
        listed = await (await client.get("/api/stations", headers=HOST)).json()
        assert "s3cret" not in str(listed)
        r = await client.post(f"/api/stations/{st_['id']}/delete", headers=HOST, json={})
        assert r.status == 200 and (await (await client.get("/api/stations", headers=HOST)).json())["stations"] == []
    finally:
        await server.close()


async def test_not_a_station(client):
    async def other(request):
        return web.json_response({"result": "moonraker"})
    app = web.Application()
    app.router.add_get("/{t:.*}", other)
    server = TestServer(app)
    await server.start_server()
    try:
        r = await _add(client, server)
        assert r.status == 409 and "not as a LaneTag Station" in (await r.json())["error"]
    finally:
        await server.close()


async def test_the_search_finds_stations(monkeypatch):
    """Find Stations: a LaneTag Station answers /api/status with its product
    and name; anything else on that port is left out."""
    import aiohttp
    from lanetag_link import discovery
    app, _ = fake_station()
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(discovery, "STATION_PORT", server.port)
        d = discovery.Discovery(session)
        await d._identify_station("127.0.0.1")
        found = [f for f in d.found.values() if f.kind == "station"]
        assert len(found) == 1 and found[0].name == "lanetag-c3" and "Station Wi-Fi 0.9.0" in found[0].note
    other = web.Application()
    other.router.add_get("/api/status", lambda r: web.json_response({"product": "Router", "device": "x"}))
    async with TestServer(other) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(discovery, "STATION_PORT", server.port)
        d = discovery.Discovery(session)
        await d._identify_station("127.0.0.1")
        assert not d.found
