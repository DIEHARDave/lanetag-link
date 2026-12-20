"""The security review's findings (2026-12-20), kept as tests."""

import base64
from importlib import resources

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from lanetag_link.store import Store
from lanetag_link.web import STORE, make_app
from tests.test_pairing import FROM_PEG, HOST, PEG, PORT, add_printer, pair


@pytest.fixture
async def client(tmp_path):
    app = make_app(Store(tmp_path), PORT, open_reader=False)
    async with TestClient(TestServer(app)) as c:
        yield c


@pytest.fixture
async def moonraker():
    """A fake Moonraker that records what reaches it and can answer HTML."""
    seen = []

    async def handler(request):
        seen.append((request.method, request.path_qs, request.headers.get("X-Api-Key"), await request.read()))
        if request.path.endswith(".html"):
            return web.Response(text="<script>alert(1)</script>", content_type="text/html")
        return web.json_response({"result": {"api_key": "SECRET"}})

    app = web.Application()
    app.router.add_route("*", "/{t:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    yield server, seen
    await server.close()


async def paired_auth(client):
    _, got = await pair(client)
    return {**FROM_PEG, "Authorization": "Bearer " + got["token"]}


async def test_double_encoded_dots_never_reach_the_printer(client, moonraker):
    server, seen = moonraker
    p = await add_printer(client, server.port)
    await client.post("/api/printers", headers=HOST, json={"id": p["id"], "host": "127.0.0.1", "api_key": "SECRET"})
    auth = await paired_auth(client)
    for path in ("server/files/config/%252e%252e/%252e%252e/%252e%252e/access/api_key",
                 "server/files/config/%2e%2e/x", "server/files/config/a%5c..%5cb"):
        r = await client.get(f"/api/printers/{p['id']}/moonraker/{path}", headers=auth)
        assert r.status == 403, path
        r = await client.get(f"/api/via/127.0.0.1/{server.port}/{path}", headers=auth)
        assert r.status == 403, path
    await client.post(f"/api/pages/paired/{(await (await client.get('/api/pages', headers=HOST)).json())['paired'][0]['id']}/grants",
                      headers=HOST, json={"grants": ["files"]})
    r = await client.delete(f"/api/via/127.0.0.1/{server.port}/server/files/config/%252e%252e/%252e%252e/%252e%252e/"
                            "server/database/item", headers=auth)
    assert r.status == 403
    assert seen == []


async def test_repeated_query_keys_and_namespace_tricks(client, moonraker):
    server, seen = moonraker
    await add_printer(client, server.port)
    auth = await paired_auth(client)
    via = f"/api/via/127.0.0.1/{server.port}"
    r = await client.get(via + "/server/database/item?namespace=fluidd&namespace=moonraker", headers=auth)
    assert r.status == 403
    pages = await (await client.get("/api/pages", headers=HOST)).json()
    await client.post(f"/api/pages/paired/{pages['paired'][0]['id']}/grants", headers=HOST, json={"grants": ["files"]})
    r = await client.post(via + "/server/database/item?namespace=moonraker", headers=auth,
                          json={"namespace": "helix-screen", "key": "x", "value": 1})
    assert r.status == 403  # body and query disagree
    r = await client.post(via + "/server/database/item", headers=auth, data=b"not json",
                          skip_auto_headers=["Content-Type"])
    assert r.status in (400, 403, 415)
    assert seen == []


async def test_proxied_answers_never_run_as_pages(client, moonraker):
    server, _ = moonraker
    await add_printer(client, server.port)
    auth = await paired_auth(client)
    r = await client.get(f"/api/via/127.0.0.1/{server.port}/server/files/config/helixscreen/x.html", headers=auth)
    assert r.status == 200 and r.content_type == "text/plain"
    assert r.headers["Content-Security-Policy"].startswith("sandbox")
    assert r.headers["Content-Disposition"] == "attachment"
    assert r.headers["X-Content-Type-Options"] == "nosniff"


async def test_api_is_never_opened_as_a_page_or_used_no_cors(client, moonraker):
    server, _ = moonraker
    await add_printer(client, server.port)
    url = f"/api/via/127.0.0.1/{server.port}/server/files/config/x.html"
    r = await client.get(url, headers={**HOST, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "cross-site"})
    assert r.status == 403
    r = await client.get("/api/scans", headers={**HOST, "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Site": "cross-site"})
    assert r.status == 403
    r = await client.get("/api/scans", headers={**HOST, "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"})
    assert r.status == 200  # Link's own page
    r = await client.get("/", headers={**HOST, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "none"})
    assert r.status == 200  # the page itself opens


async def test_shared_printers_wait_for_approval_and_must_be_on_the_lan(client):
    auth = await paired_auth(client)
    share = {"printers": [{"name": "Lan", "url": "http://192.168.1.50:7125"},
                          {"name": "Public", "url": "http://8.8.8.8:7125"},
                          {"name": "Loop", "url": "http://127.0.0.1:7125"},
                          {"name": "Evil", "url": "http://evil.example:80"},
                          {"name": "Mdns", "url": "http://ad5x.local:7125"}],
             "spoolman": "http://evil.example:7912"}
    r = await client.post("/api/printers/share", headers=auth, json=share)
    d = await r.json()
    assert sorted(p["name"] for p in d["added"]) == ["Lan", "Mdns"] and all(p["pending"] for p in d["added"])
    assert {"8.8.8.8", "127.0.0.1", "evil.example", "http://evil.example:7912"} <= set(d["refused"])
    lan = next(p for p in d["added"] if p["name"] == "Lan")
    r = await client.post("/api/target", headers=auth, json={"printer": lan["id"], "slot": 0})
    assert r.status == 409
    r = await client.get("/api/via/192.168.1.50/7125/server/info", headers=auth)
    assert r.status == 404
    r = await client.get(f"/api/printers/{lan['id']}/moonraker/server/info", headers=auth)
    assert r.status == 403
    r = await client.post(f"/api/printers/{lan['id']}/approve", headers=auth, json={})
    assert r.status == 403  # only Link's own page approves
    r = await client.post(f"/api/printers/{lan['id']}/approve", headers=HOST, json={})
    assert r.status == 200 and (await r.json())["printer"]["pending"] is False
    r = await client.post("/api/target", headers=auth, json={"printer": lan["id"], "slot": 0})
    assert r.status == 200


async def test_shared_spoolman_waits_for_approval(client):
    auth = await paired_auth(client)
    r = await client.post("/api/printers/share", headers=auth, json={"printers": [], "spoolman": "192.168.1.20:7912"})
    assert (await r.json())["spoolman"] == "http://192.168.1.20:7912"
    r = await client.get("/api/via/192.168.1.20/7912/api/v1/info", headers=auth)
    assert r.status == 404  # not approved yet
    v = await (await client.get("/api/spoolman", headers=HOST)).json()
    assert v["pending"] == ["http://192.168.1.20:7912"]
    r = await client.post("/api/spoolman/pending", headers=HOST, json={"url": "http://192.168.1.20:7912", "approve": True})
    assert (await r.json())["shared"] == ["http://192.168.1.20:7912"]


async def test_saved_secrets_never_follow_a_new_address(client):
    r = await client.post("/api/printers", headers=HOST, json={"host": "192.168.1.5", "api_key": "K", "ssh_password": "P"})
    pid = (await r.json())["printer"]["id"]
    store = client.server.app[STORE]
    assert store.secret(pid, "api_key") == "K"
    await client.post("/api/printers", headers=HOST, json={"id": pid, "host": "192.168.1.66"})
    assert store.secret(pid, "api_key") == "" and store.secret(pid, "ssh_password") == ""
    await client.post("/api/printers", headers=HOST, json={"id": pid, "host": "192.168.1.67", "api_key": "K2"})
    assert store.secret(pid, "api_key") == "K2"  # entered again with the change: kept


async def test_station_password_never_follows_a_new_address(client):
    got = []

    def station(with_password):
        async def status(request):
            got.append(request.headers.get("Authorization"))
            if with_password and request.headers.get("Authorization") != "Basic " + base64.b64encode(b"admin:pw").decode():
                return web.Response(status=401)
            return web.json_response({"device": "st", "reader": {"ok": True, "name": "PN532"}, "printers": [], "active": 0})
        app = web.Application()
        app.router.add_get("/api/status", status)
        return TestServer(app)

    first, second = station(True), station(False)
    await first.start_server(); await second.start_server()
    try:
        r = await client.post("/api/stations", headers=HOST, json={"host": f"127.0.0.1:{first.port}", "password": "pw"})
        sid = (await r.json())["station"]["id"]
        got.clear()
        r = await client.post("/api/stations", headers=HOST, json={"id": sid, "host": f"127.0.0.1:{second.port}"})
        assert r.status == 200 and got == [None]  # the new address never saw the password
        assert (await r.json())["station"]["password_set"] is False
    finally:
        await first.close(); await second.close()


def test_page_escapes_slots_and_colors_and_has_no_inline_script():
    js = resources.files("lanetag_link").joinpath("static/app.js").read_text()
    html = resources.files("lanetag_link").joinpath("static/index.html").read_text()
    assert 'data-slot="${x.slot}"' not in js and "slotNum(x.slot)" in js
    assert "esc(x.color)" not in js and "hexColor(x.color)" in js
    assert "<script>" not in html and '<script src="app.js"></script>' in html


async def test_embedded_refuses_dns_rebinding(tmp_path, monkeypatch):
    parent = web.Application()
    parent.add_subapp("/lanetag/", make_app(Store(tmp_path), PORT, open_reader=False, embedded=True))
    async with TestClient(TestServer(parent)) as c:
        for host in ("192.168.1.206:8095", "printwarden:8095", "printwarden.local:8095", "[fd00::5]:8095", "localhost:8095"):
            r = await c.get("/lanetag/api/status", headers={"Host": host})
            assert r.status == 200, host
        for host in ("rebind.evil.example:8095", "evil.example"):
            r = await c.post("/lanetag/api/settings", headers={"Host": host, "Origin": f"http://{host}"}, json={"pages": []})
            assert r.status == 421, host
        monkeypatch.setenv("LANETAG_LINK_HOSTS", "pw.example.com")
        r = await c.get("/lanetag/api/status", headers={"Host": "pw.example.com:8095"})
        assert r.status == 200


def test_fix_access_ssh_writes_only_config_files():
    from lanetag_link.access import ssh_write_refused
    for ok in ("/home/pi/printer_data/config/moonraker.conf", "/usr/data/config/mod_data/user.moonraker.conf",
               "/home/klipper/printer_data/config/moonraker.conf", "/opt/config/92_lanetag_link.cfg",
               "/root/printer_data/config/moonraker.conf"):
        assert ssh_write_refused(ok) is None, ok
    for bad in ("/etc/cron.d/92_lanetag_link", "/etc/moonraker.conf", "/root/.ssh/authorized_keys.conf",
                "/home/pi/printer_data/config/../../../../etc/x.conf", "relative/moonraker.conf",
                "/usr/lib/systemd/x.conf", "/home/pi/.bashrc.cfg"):
        assert ssh_write_refused(bad) is not None, bad


async def test_fix_access_needs_the_shown_diff(client):
    r = await client.post("/api/printers", headers=HOST, json={"host": "192.168.1.5"})
    pid = (await r.json())["printer"]["id"]
    from lanetag_link import access
    with pytest.raises(access.AccessError, match="look at the change first"):
        await access.apply(None, client.server.app[STORE], client.server.app[STORE].printer(pid))


async def test_config_reads_need_the_files_grant(client, moonraker):
    server, seen = moonraker
    await add_printer(client, server.port)
    auth = await paired_auth(client)
    via = f"/api/via/127.0.0.1/{server.port}"
    for path in ("server/files/config/moonraker.conf", "server/files/config/printer.cfg", "server/config"):
        r = await client.get(f"{via}/{path}", headers=auth)
        assert r.status == 403 and "Change files on printers" in (await r.json())["error"], path
    r = await client.get(f"{via}/server/files/config/helixscreen/settings.json", headers=auth)
    assert r.status == 200  # HelixScreen's own folder: the Layout Editor
    pages = await (await client.get("/api/pages", headers=HOST)).json()
    await client.post(f"/api/pages/paired/{pages['paired'][0]['id']}/grants", headers=HOST, json={"grants": ["files"]})
    r = await client.get(f"{via}/server/files/config/moonraker.conf", headers=auth)
    assert r.status == 200


def test_a_forged_bambu_reply_cant_break_find_printers():
    from lanetag_link.discovery import Discovery
    d = Discovery(None)
    d._bambu_reply(b"NOTIFY * HTTP/1.1\r\nLocation: evil<script>\r\nDevModel.bambu.com: X1C\r\nbambulab\r\n", "192.168.1.77")
    snap = d.snapshot()
    assert [f["host"] for f in snap["found"]] == ["192.168.1.77"]


async def test_links_own_page_shares_without_approval(tmp_path):
    """PrintWarden's own Pegboard is Link's own page there: no pending."""
    parent = web.Application()
    parent.add_subapp("/lanetag/", make_app(Store(tmp_path), PORT, open_reader=False, embedded=True))
    async with TestClient(TestServer(parent)) as c:
        own = {"Host": "192.168.1.206:8095", "Origin": "http://192.168.1.206:8095"}
        r = await c.post("/lanetag/api/printers/share", headers=own,
                         json={"printers": [{"name": "C5", "url": "http://192.168.1.107:7125"}], "spoolman": "192.168.1.206:7912"})
        d = await r.json()
        assert d["added"][0]["pending"] is False
        v = await (await c.get("/lanetag/api/spoolman", headers={"Host": "192.168.1.206:8095"})).json()
        assert v["shared"] == ["http://192.168.1.206:7912"] and v["pending"] == []


def test_disguised_loopback_names_are_not_lan_hosts():
    from lanetag_link.web import lan_host
    for bad in ("0", "2130706433", "0x7f000001", "0x7f000001.local", "localhost", "127.0.0.1", "::1", "169.254.1.1"):
        assert not lan_host(bad), bad
    for ok in ("192.168.1.50", "10.0.0.7", "ad5x", "ad5x.local", "printer-2", "fd00::5"):
        assert lan_host(ok), ok


async def test_shared_printers_are_capped(client):
    auth = await paired_auth(client)
    printers = [{"name": f"p{i}", "url": f"http://192.168.5.{i}:7125"} for i in range(1, 60)]
    d = await (await client.post("/api/printers/share", headers=auth, json={"printers": printers})).json()
    assert len(d["added"]) == 20 and len(d["refused"]) == 39


async def test_db_writes_go_out_as_checked_json(client, moonraker):
    server, seen = moonraker
    await add_printer(client, server.port)
    auth = await paired_auth(client)
    pages = await (await client.get("/api/pages", headers=HOST)).json()
    await client.post(f"/api/pages/paired/{pages['paired'][0]['id']}/grants", headers=HOST, json={"grants": ["files"]})
    via = f"/api/via/127.0.0.1/{server.port}/server/database/item?namespace=helix-screen"
    r = await client.post(via, headers={**auth, "Content-Type": "application/x-www-form-urlencoded"},
                          data=b'{"a":"&namespace=moonraker&key=x&value=1&"}')
    assert r.status == 415 and seen == []
    r = await client.post(via, headers=auth, json={"key": "home_layout", "value": {"pages": []}})
    assert r.status == 200
    import json as _json
    sent = _json.loads(seen[-1][3])
    assert sent["namespace"] == "helix-screen" and sent["key"] == "home_layout"


async def test_ssh_password_stays_with_its_ssh_port(client):
    r = await client.post("/api/printers", headers=HOST, json={"host": "192.168.1.5", "ssh_password": "P"})
    pid = (await r.json())["printer"]["id"]
    await client.post("/api/printers", headers=HOST, json={"id": pid, "host": "192.168.1.5", "ssh_port": 2222})
    assert client.server.app[STORE].secret(pid, "ssh_password") == ""


async def test_pages_can_pair_with_an_embedded_link(tmp_path):
    """PrintWarden mounts Link at /lanetag/: route names carry that prefix, and
    pairing and the page routes must still be recognized."""
    import tempfile
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from lanetag_link.store import Store
    from lanetag_link.web import make_app
    st = Store(tmp_path)
    st.config["pages"] = ["https://peg.example"]
    st.config["origins"] = ["https://peg.example"]
    root = web.Application()
    root.add_subapp("/lanetag/", make_app(st, 8095, open_reader=False, embedded=True))
    here = {"Host": "10.0.0.5:8095"}
    page = {**here, "Origin": "https://peg.example"}
    async with TestClient(TestServer(root)) as c:
        r = await c.post("/lanetag/api/pair", headers=page, json={"name": "Pegboard"})
        assert r.status == 200
        req = await r.json()
        r = await c.post(f"/lanetag/api/pages/{req['id']}/answer", headers=here, json={"allow": True})
        assert r.status == 200
        got = await (await c.get(f"/lanetag/api/pair/{req['id']}", headers=page)).json()
        auth = {**page, "Authorization": "Bearer " + got["token"]}
        r = await c.get("/lanetag/api/scans", headers=auth)
        assert r.status == 200
        # still only the page routes
        assert (await c.post("/lanetag/api/settings", headers=auth, json={"pages": []})).status == 403
