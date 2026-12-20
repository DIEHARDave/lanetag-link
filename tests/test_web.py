import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

from lanetag_link.discovery import classify_moonraker
from lanetag_link.store import Store
from lanetag_link.web import make_app

PORT = 7140
HOST = {"Host": f"localhost:{PORT}"}


@pytest.fixture
async def client(tmp_path):
    app = make_app(Store(tmp_path), PORT)
    async with TestClient(TestServer(app)) as c:
        yield c


async def test_rejects_unknown_host(client):
    r = await client.get("/api/status", headers={"Host": "evil.example:7140"})
    assert r.status == 421


async def test_rejects_other_origin(client):
    r = await client.post("/api/printers", headers={**HOST, "Origin": "https://evil.example"},
                          json={"host": "10.0.0.5"})
    assert r.status == 403


async def test_post_must_be_json(client):
    r = await client.post("/api/printers", headers={**HOST, "Content-Type": "text/plain"}, data="host=1")
    assert r.status == 415


async def test_secrets_stay_out_of_answers(client, tmp_path):
    r = await client.post("/api/printers", headers={**HOST, "Origin": f"http://localhost:{PORT}"},
                          json={"host": "10.0.0.5", "ssh_password": "hunter2", "api_key": "k"})
    assert r.status == 200
    body = await r.json()
    assert "hunter2" not in json.dumps(body)
    assert body["printer"]["ssh_password_set"] is True
    r = await client.get("/api/printers", headers=HOST)
    assert "hunter2" not in await r.text()
    assert "hunter2" not in (tmp_path / "config.json").read_text()
    assert "hunter2" in (tmp_path / "secrets.json").read_text()


async def test_empty_secret_keeps_and_blank_clears(client, tmp_path):
    r = await client.post("/api/printers", headers=HOST, json={"host": "10.0.0.5", "ssh_password": "pw"})
    pid = (await r.json())["printer"]["id"]
    await client.post("/api/printers", headers=HOST, json={"id": pid, "host": "10.0.0.5"})
    assert "pw" in (tmp_path / "secrets.json").read_text()
    await client.post("/api/printers", headers=HOST, json={"id": pid, "host": "10.0.0.5", "ssh_password": ""})
    assert pid not in json.loads((tmp_path / "secrets.json").read_text())


async def test_settings_validate_origins(client):
    r = await client.post("/api/settings", headers=HOST, json={"origins": ["https://x.example/path"]})
    assert r.status == 400
    r = await client.post("/api/settings", headers=HOST, json={"origins": ["https://x.example/"]})
    assert (await r.json())["origins"] == ["https://x.example"]


async def test_settings_refuse_big_subnet(client):
    r = await client.post("/api/settings", headers=HOST, json={"subnets": ["10.0.0.0/16"]})
    assert r.status == 400


def test_classify_like_the_station():
    assert classify_moonraker(["zmod", "zmod_ifs", "lanetag_klipper", "extruder"], [])["method"] == "lanetag_klipper"
    c = classify_moonraker(["zmod", "extruder", "extruder1", "extruder2", "extruder3"], [])
    assert (c["model"], c["method"]) == ("creator5", "zmod_basic")
    assert classify_moonraker(["print_task_config"], ["spoollink"])["method"] == "snapmaker"
    assert classify_moonraker(["AFC", "extruder"], [])["method"] == "afc"
    assert classify_moonraker(["box_stepper slot0"], [])["model"] == "qidi"
    assert classify_moonraker(["extruder"], [])["method"] == "lane_data"
    assert classify_moonraker(["lanetag_klipper", "ff_nfc", "extruder"], [])["method"] == "lanetag_klipper"


async def test_target_must_be_a_known_printer(client):
    r = await client.post("/api/target", headers=HOST, json={"printer": "nope", "slot": 0})
    assert r.status == 404
    r = await client.post("/api/target", headers=HOST, json={"printer": "", "slot": -1})
    assert r.status == 400
    r = await client.post("/api/target", headers=HOST, json={"printer": "", "slot": 0})
    assert r.status == 200


async def test_readers_lists_ports_and_state(client):
    r = await client.get("/api/readers", headers=HOST)
    data = await r.json()
    assert data["reader"]["state"] == "closed" and isinstance(data["ports"], list)


async def test_open_unknown_port_is_refused(client):
    r = await client.post("/api/readers", headers=HOST, json={"path": "/dev/does-not-exist"})
    assert r.status == 404


async def test_scale_needs_an_open_reader(client):
    r = await client.post("/api/scale", headers=HOST, json={"tare": True})
    assert r.status == 409


async def test_events_stream_sends_scans(client):
    r = await client.get("/api/events", headers=HOST)
    assert r.headers["Content-Type"].startswith("text/event-stream")
    assert (await r.content.readline()).startswith(b": hello")
    from lanetag_link.web import SCANS
    from tests.test_scans import openspool_tag
    client.server.app[SCANS].on_tag(openspool_tag(), "Fake")
    await r.content.readline()
    assert (await r.content.readline()) == b"event: scan\n"
    assert b'"material":"PETG"' in await r.content.readline()
    r.close()


def test_name_order_fluidd_mainsail_then_typed(tmp_path):
    store = Store(tmp_path)
    p = store.upsert_printer({"host": "10.0.0.5", "name": "Shop AD5X"})
    assert store.public_printer(p)["name"] == "Shop AD5X"
    assert store.set_ui_name(p["id"], "AD5X-1", "fluidd")
    pub = store.public_printer(store.printer(p["id"]))
    assert pub["name"] == "AD5X-1" and pub["manual_name"] == "Shop AD5X"
    assert not store.set_ui_name(p["id"], "AD5X-1", "fluidd")
    # Editing keeps the UI name; clearing it in the UI brings the typed one back.
    store.upsert_printer({"id": p["id"], "host": "10.0.0.5", "name": "Garage"})
    assert store.public_printer(store.printer(p["id"]))["name"] == "AD5X-1"
    store.set_ui_name(p["id"], "", "")
    assert store.public_printer(store.printer(p["id"]))["name"] == "Garage"


async def test_ui_name_prefers_fluidd(monkeypatch):
    from lanetag_link.moonraker import Moonraker
    values = {"fluidd": "  ", "mainsail": "Mainsail Name"}

    async def db_item(self, ns, key):
        return values[ns]

    monkeypatch.setattr(Moonraker, "db_item", db_item)
    mr = Moonraker(None, "h")
    assert await mr.ui_name() == ("Mainsail Name", "mainsail")
    values["fluidd"] = "Fluidd Name"
    assert await mr.ui_name() == ("Fluidd Name", "fluidd")
    values.update(fluidd=None, mainsail=None)
    assert await mr.ui_name() == ("", "")


async def test_link_ip_setting(client):
    r = await client.post("/api/settings", headers=HOST, json={"link_ip": "not an ip"})
    assert r.status == 400
    r = await client.post("/api/settings", headers=HOST, json={"link_ip": "192.168.1.206"})
    assert r.status == 200 and (await r.json())["link_ip"] == "192.168.1.206"


async def test_page_only_target(client):
    r = await client.post("/api/target", headers=HOST, json={"printer": "page", "slot": 0})
    assert r.status == 200 and (await r.json())["target"]["printer"] == "page"
