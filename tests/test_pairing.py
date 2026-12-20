import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from lanetag_link.store import Store
from lanetag_link.web import make_app

PORT = 7140
HOST = {"Host": f"localhost:{PORT}"}
PEG = "https://projects.die-hard.net"
FROM_PEG = {**HOST, "Origin": PEG}


@pytest.fixture
async def client(tmp_path):
    app = make_app(Store(tmp_path), PORT, open_reader=False)
    async with TestClient(TestServer(app)) as c:
        yield c


async def pair(client, origin=PEG, allow=True):
    r = await client.post("/api/pair", headers={**HOST, "Origin": origin}, json={"name": "Pegboard"})
    assert r.status == 200
    req = await r.json()
    waiting = (await (await client.get("/api/pages", headers=HOST)).json())["waiting"]
    assert waiting[0]["code"] == req["code"] and waiting[0]["origin"] == origin
    r = await client.post(f"/api/pages/{req['id']}/answer", headers=HOST, json={"allow": allow})
    assert r.status == 200
    return req, await (await client.get(f"/api/pair/{req['id']}", headers={**HOST, "Origin": origin})).json()


async def test_preflight_answers_allowed_page_only(client):
    r = await client.options("/api/scans", headers={**FROM_PEG, "Access-Control-Request-Method": "GET",
                                                     "Access-Control-Request-Private-Network": "true"})
    assert r.status == 204
    assert r.headers["Access-Control-Allow-Origin"] == PEG
    assert r.headers["Access-Control-Allow-Private-Network"] == "true"
    r = await client.options("/api/scans", headers={**HOST, "Origin": "https://evil.example"})
    assert r.status == 403 and "Access-Control-Allow-Origin" not in r.headers


async def test_unpaired_page_is_refused_but_can_read_why(client):
    r = await client.get("/api/scans", headers=FROM_PEG)
    assert r.status == 401 and r.headers["Access-Control-Allow-Origin"] == PEG
    assert "pair" in (await r.json())["error"]


async def test_pairing_gives_a_token_once(client):
    req, got = await pair(client)
    assert got["state"] == "allowed" and len(got["token"]) > 20
    again = await (await client.get(f"/api/pair/{req['id']}", headers=FROM_PEG)).json()
    assert again == {"state": "expired"}
    # The token is kept only as a hash.
    from lanetag_link.web import STORE
    cfg = client.server.app[STORE].config
    assert got["token"] not in str(cfg)


async def test_paired_page_may_use_page_routes_only(client):
    _, got = await pair(client)
    auth = {**FROM_PEG, "Authorization": "Bearer " + got["token"]}
    r = await client.get("/api/scans", headers=auth)
    assert r.status == 200 and r.headers["Access-Control-Allow-Origin"] == PEG
    status = await (await client.get("/api/status", headers=auth)).json()
    assert status["product"] == "LaneTag Link" and "settings_folder" not in status
    for path, body in (("/api/settings", {"origins": []}), ("/api/printers", {"host": "1.2.3.4"}),
                       ("/api/spoolman", {"url": ""})):
        r = await client.post(path, headers=auth, json=body)
        assert r.status == 403, path


async def test_token_only_works_from_its_own_origin(client):
    await client.post("/api/settings", headers=HOST, json={"pages": [PEG, "http://192.168.1.206:8095"]})
    _, got = await pair(client)
    r = await client.get("/api/scans", headers={**HOST, "Origin": "http://192.168.1.206:8095",
                                                 "Authorization": "Bearer " + got["token"]})
    assert r.status == 401


async def test_events_take_the_token_in_the_query(client):
    _, got = await pair(client)
    r = await client.get("/api/events?token=" + got["token"], headers=FROM_PEG)
    assert r.status == 200 and r.headers["Access-Control-Allow-Origin"] == PEG
    assert (await r.content.readline()).startswith(b": hello")
    r.close()


async def test_denied_and_removed(client):
    _, got = await pair(client, allow=False)
    assert got == {"state": "denied"}
    _, got = await pair(client)
    pages = await (await client.get("/api/pages", headers=HOST)).json()
    r = await client.post(f"/api/pages/paired/{pages['paired'][0]['id']}/remove", headers=HOST, json={})
    assert r.status == 200
    r = await client.get("/api/scans", headers={**FROM_PEG, "Authorization": "Bearer " + got["token"]})
    assert r.status == 401


async def test_page_not_on_the_list_cannot_even_ask(client):
    r = await client.post("/api/pair", headers={**HOST, "Origin": "https://evil.example"}, json={})
    assert r.status == 403


async def test_proxy_passes_allowed_reads_only(client, tmp_path):
    seen = []

    async def moonraker(request):
        seen.append(request.path_qs)
        return web.json_response({"result": {"ok": True}})

    fake = web.Application()
    fake.router.add_get("/{tail:.*}", moonraker)
    server = TestServer(fake)
    await server.start_server()
    try:
        r = await client.post("/api/printers", headers=HOST, json={"host": "127.0.0.1", "moonraker_port": server.port})
        pid = (await r.json())["printer"]["id"]
        _, got = await pair(client)
        auth = {**FROM_PEG, "Authorization": "Bearer " + got["token"]}
        r = await client.get(f"/api/printers/{pid}/moonraker/printer/objects/query?print_stats", headers=auth)
        assert r.status == 200 and (await r.json())["result"]["ok"]
        assert seen == ["/printer/objects/query?print_stats="]
        r = await client.get(f"/api/printers/{pid}/moonraker/printer/gcode/script?script=G28", headers=auth)
        assert r.status == 403
        r = await client.get(f"/api/printers/{pid}/moonraker/server/database/item?namespace=fluidd&key=x", headers=auth)
        assert r.status == 200
        r = await client.get(f"/api/printers/{pid}/moonraker/server/database/item?namespace=moonraker", headers=auth)
        assert r.status == 403
        r = await client.get("/api/printers/nope/moonraker/server/info", headers=auth)
        assert r.status == 404
        assert len(seen) == 2
    finally:
        await server.close()


async def test_only_allowed_pages_may_frame_links_page(client):
    r = await client.get("/", headers=HOST)
    csp = r.headers["Content-Security-Policy"]
    assert "frame-ancestors 'self' https://projects.die-hard.net" in csp
    assert "X-Frame-Options" not in r.headers
    r = await client.get("/api/scans", headers=HOST)
    assert r.headers["X-Frame-Options"] == "DENY"


async def test_tools_reach_shared_printers_by_address(client):
    async def moonraker(request):
        if request.path.startswith("/server/files/config/"):
            return web.Response(text="[layout]\nwidgets: a,b\n", content_type="text/plain")
        return web.json_response({"result": {"path": request.path}})

    fake = web.Application()
    fake.router.add_get("/{tail:.*}", moonraker)
    server = TestServer(fake)
    await server.start_server()
    try:
        _, got = await pair(client)
        auth = {**FROM_PEG, "Authorization": "Bearer " + got["token"]}
        via = f"/api/via/127.0.0.1/{server.port}"
        r = await client.get(via + "/server/info", headers=auth)
        assert r.status == 404  # not on Link's list yet
        share = {"printers": [{"name": "Bench", "url": f"http://127.0.0.1:{server.port}"},
                              {"name": "bad", "url": "file:///etc/passwd"}]}
        r = await client.post("/api/printers/share", headers=auth, json=share)
        assert [p["name"] for p in (await r.json())["added"]] == ["Bench"]
        r = await client.post("/api/printers/share", headers=auth, json=share)
        assert (await r.json())["added"] == []  # nothing twice
        r = await client.get(via + "/server/info", headers=auth)
        assert r.status == 200 and (await r.json())["result"]["path"] == "/server/info"
        assert r.headers["Access-Control-Allow-Origin"] == PEG
        r = await client.get(via + "/server/files/config/helixscreen/settings.json", headers=auth)
        assert r.status == 200 and "widgets" in await r.text() and r.content_type == "text/plain"
        r = await client.get(via + "/server/files/config/../moonraker.conf", headers=auth)
        assert r.status in (403, 404)
        r = await client.get(via + "/printer/gcode/script?script=G28", headers=auth)
        assert r.status == 403
    finally:
        await server.close()
