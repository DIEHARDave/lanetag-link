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


async def add_printer(client, port):
    """A printer added on Link's own page (fake Moonraker on 127.0.0.1)."""
    r = await client.post("/api/printers", headers=HOST, json={"name": "Bench", "host": "127.0.0.1", "moonraker_port": port})
    assert r.status == 200
    return (await r.json())["printer"]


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
    # What it does, for the page's wording; nothing about this computer
    assert status["embedded"] is False and status["stations"] == 0 and "readers" in status
    # Before pairing: only that it is a Link, and whether it is PrintWarden's
    r = await client.get("/api/status", headers=FROM_PEG)
    body = await r.json()
    assert r.status == 401 and body["product"] == "LaneTag Link" and body["embedded"] is False
    assert set(body) == {"error", "product", "embedded"}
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


async def test_only_paired_pages_may_frame_links_page(client):
    r = await client.get("/", headers=HOST)
    csp = r.headers["Content-Security-Policy"]
    assert csp.endswith("frame-ancestors 'self'")  # allowed to ask, not paired: no
    assert "script-src 'self';" in csp and "unsafe-inline'; frame" not in csp
    await pair(client)
    r = await client.get("/", headers=HOST)
    assert "frame-ancestors 'self' https://projects.die-hard.net" in r.headers["Content-Security-Policy"]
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
        await add_printer(client, server.port)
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


async def test_writes_need_the_pages_grant(client):
    seen = []

    async def moonraker(request):
        body = await request.read()
        seen.append((request.method, request.path_qs, request.content_type, body))
        return web.json_response({"result": "ok"}, status=201 if "upload" in request.path else 200)

    fake = web.Application()
    fake.router.add_route("*", "/{tail:.*}", moonraker)
    server = TestServer(fake)
    await server.start_server()
    try:
        _, got = await pair(client)
        auth = {**FROM_PEG, "Authorization": "Bearer " + got["token"]}
        await add_printer(client, server.port)
        via = f"/api/via/127.0.0.1/{server.port}"
        from aiohttp import FormData
        def upload():
            form = FormData()
            form.add_field("root", "config")
            form.add_field("file", b"[layout]\n", filename="layout.cfg", content_type="text/plain")
            return form
        r = await client.post(via + "/server/files/upload", headers=auth, data=upload())
        assert r.status == 403 and "allow it on LaneTag Link's page" in (await r.json())["error"]
        assert seen == []
        pages = await (await client.get("/api/pages", headers=HOST)).json()
        assert set(pages["grants"]) == {"files", "printer", "system", "spoolman"}
        pid = pages["paired"][0]["id"]
        r = await client.post(f"/api/pages/paired/{pid}/grants", headers=HOST, json={"grants": ["files", "bogus"]})
        assert (await r.json())["paired"][0]["grants"] == ["files"]
        r = await client.post(via + "/server/files/upload", headers=auth, data=upload())
        assert r.status == 201
        method, path, ctype, body = seen[-1]
        assert method == "POST" and ctype == "multipart/form-data" and b"[layout]" in body
        r = await client.post(via + "/printer/gcode/script?script=G28", headers=auth)
        assert r.status == 403  # files only
        r = await client.delete(via + "/server/files/config/old.cfg", headers=auth)
        assert r.status == 200 and seen[-1][:2] == ("DELETE", "/server/files/config/old.cfg")
        await client.post(f"/api/pages/paired/{pid}/grants", headers=HOST, json={"grants": ["files", "printer", "system"]})
        r = await client.post(via + "/printer/gcode/script?script=G28", headers=auth)
        assert r.status == 200 and seen[-1][1] == "/printer/gcode/script?script=G28"
        r = await client.post(via + "/machine/reboot", headers=auth)
        assert r.status == 403  # never passed on
        # Link's own page can't change grants from another page's token
        r = await client.post(f"/api/pages/paired/{pid}/grants", headers=auth, json={"grants": []})
        assert r.status == 403
    finally:
        await server.close()


async def test_helix_namespaces(client):
    seen = []

    async def moonraker(request):
        seen.append((request.method, request.path_qs, await request.read()))
        return web.json_response({"result": {"value": {}}})

    fake = web.Application()
    fake.router.add_route("*", "/{tail:.*}", moonraker)
    server = TestServer(fake)
    await server.start_server()
    try:
        _, got = await pair(client)
        auth = {**FROM_PEG, "Authorization": "Bearer " + got["token"]}
        await add_printer(client, server.port)
        via = f"/api/via/127.0.0.1/{server.port}"
        r = await client.get(via + "/server/database/item?namespace=helix-screen&key=home_layout", headers=auth)
        assert r.status == 200  # the Layout Editor's read
        pages = await (await client.get("/api/pages", headers=HOST)).json()
        await client.post(f"/api/pages/paired/{pages['paired'][0]['id']}/grants", headers=HOST, json={"grants": ["files"]})
        r = await client.post(via + "/server/database/item", headers=auth,
                              json={"namespace": "helix_plugin_manager", "key": "installed", "value": {"x": 1}})
        assert r.status == 200 and b"helix_plugin_manager" in seen[-1][2]
        r = await client.post(via + "/server/database/item", headers=auth,
                              json={"namespace": "moonraker", "key": "x", "value": 1})
        assert r.status == 403 and len(seen) == 2
    finally:
        await server.close()


async def test_embedded_under_another_server(tmp_path):
    """PrintWarden mounts Link at /lanetag/ and is reached by its own address."""
    parent = web.Application()
    parent.add_subapp("/lanetag/", make_app(Store(tmp_path), PORT, open_reader=False, embedded=True))
    async with TestClient(TestServer(parent)) as c:
        here = {"Host": "192.168.1.206:8095"}
        r = await c.get("/lanetag/", headers=here)
        assert r.status == 200 and "LaneTag Link" in await r.text()
        r = await c.get("/lanetag/api/status", headers=here)
        assert r.status == 200 and (await r.json())["product"] == "LaneTag Link"
        r = await c.post("/lanetag/api/target", headers={**here, "Origin": "http://192.168.1.206:8095"},
                         json={"printer": "", "slot": 0})
        assert r.status == 200  # the page this server serves is Link's own page
        r = await c.post("/lanetag/api/target", headers={**here, "Origin": "https://evil.example"},
                         json={"printer": "", "slot": 0})
        assert r.status == 403
        r = await c.get("/lanetag/api/scans", headers={**here, "Origin": PEG})
        assert r.status == 401  # Pegboard Online can still pair with it


async def test_headless_by_default_inside_another_server(tmp_path):
    parent = web.Application()
    parent.add_subapp("/lanetag/", make_app(Store(tmp_path), PORT, open_reader=False, embedded=True))
    async with TestClient(TestServer(parent)) as c:
        here = {"Host": "192.168.1.206:8095"}
        own = {**here, "Origin": "http://192.168.1.206:8095"}
        assert (await (await c.get("/lanetag/api/status", headers=here)).json())["readers"] is False
        r = await c.post("/lanetag/api/readers", headers=own, json={"path": "/dev/ttyUSB0"})
        assert r.status == 409 and "turn them on" in (await r.json())["error"]
        r = await c.post("/lanetag/api/settings", headers=own, json={"readers": True})
        assert (await r.json())["readers"] is True
        r = await c.post("/lanetag/api/readers", headers=own, json={"path": "/dev/does-not-exist"})
        assert r.status == 404  # now it tries (no such port here)


async def test_readers_on_by_default_on_a_desktop(client):
    assert (await (await client.get("/api/status", headers=HOST)).json())["readers"] is True


async def test_spoolman_through_link(client):
    seen = []

    async def spoolman(request):
        body = await request.read()
        seen.append((request.method, request.path_qs, body))
        return web.json_response({"id": 27, "remaining_weight": 500})

    fake = web.Application()
    fake.router.add_route("*", "/{tail:.*}", spoolman)
    server = TestServer(fake)
    await server.start_server()
    try:
        _, got = await pair(client)
        auth = {**FROM_PEG, "Authorization": "Bearer " + got["token"]}
        via = f"/api/via/127.0.0.1/{server.port}"
        r = await client.get(via + "/api/v1/spool/27", headers=auth)
        assert r.status == 404  # a Spoolman Link doesn't know
        from lanetag_link.web import STORE
        client.server.app[STORE].config["spoolman_shared"] = [f"http://127.0.0.1:{server.port}"]
        r = await client.get(via + "/api/v1/spool/27?allow_archived=false", headers=auth)
        assert r.status == 200 and (await r.json())["id"] == 27
        assert seen[-1][:2] == ("GET", "/api/v1/spool/27?allow_archived=false")
        r = await client.patch(via + "/api/v1/spool/27", headers=auth, json={"location": "Shelf A"})
        assert r.status == 403 and "allow it on LaneTag Link's page" in (await r.json())["error"]
        assert len(seen) == 1
        pages = await (await client.get("/api/pages", headers=HOST)).json()
        await client.post(f"/api/pages/paired/{pages['paired'][0]['id']}/grants", headers=HOST, json={"grants": ["spoolman"]})
        r = await client.patch(via + "/api/v1/spool/27", headers=auth, json={"location": "Shelf A"})
        assert r.status == 200 and seen[-1][0] == "PATCH" and b"Shelf A" in seen[-1][2]
        r = await client.put(via + "/api/v1/spool/27/measure", headers=auth, json={"weight": 700})
        assert r.status == 200 and seen[-1][:2] == ("PUT", "/api/v1/spool/27/measure")
        r = await client.delete(via + "/api/v1/spool/27", headers=auth)
        assert r.status == 200 and seen[-1][0] == "DELETE"
        r = await client.get(via + "/api/v1/../../etc/passwd", headers=auth)
        assert r.status in (403, 404)
    finally:
        await server.close()


async def test_hydrakit_list_and_set(client):
    """HydraKit on the Sovol M1D: its list is a read, switching a plugin needs
    the "system" grant, and nothing else of its API is passed on."""
    seen = []

    async def moonraker(request):
        seen.append((request.method, request.path, await request.json() if request.can_read_body else None))
        return web.json_response({"result": {"plugins": [], "ready": True}})
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", moonraker)
    async with TestServer(app) as mr:
        p = await add_printer(client, mr.port)
        _, got = await pair(client)
        auth = {**FROM_PEG, "Authorization": "Bearer " + got["token"]}
        via = f"/api/via/127.0.0.1/{mr.port}/"
        r = await client.get(via + "server/hydrakit/list", headers=auth)
        assert r.status == 200 and (await r.json())["result"]["ready"] is True
        body = {"name": "fluidd", "enabled": True}
        assert (await client.post(via + "server/hydrakit/set", headers=auth, json=body)).status == 403
        pages = (await (await client.get("/api/pages", headers=HOST)).json())["paired"]
        r = await client.post(f"/api/pages/paired/{pages[0]['id']}/grants", headers=HOST, json={"grants": ["system"]})
        assert r.status == 200
        assert (await client.post(via + "server/hydrakit/set", headers=auth, json=body)).status == 200
        assert seen[-1] == ("POST", "/server/hydrakit/set", body)
        # Moonraker 0.9 there updates a plugin with "client", not "upgrade"
        body = {"name": "lanetag-klipper"}
        assert (await client.post(via + "machine/update/client", headers=auth, json=body)).status == 200
        assert seen[-1] == ("POST", "/machine/update/client", body)
        n = len(seen)
        assert (await client.post(via + "machine/update/full", headers=auth, json={})).status == 403
        assert (await client.post(via + "server/hydrakit/other", headers=auth, json={})).status == 403
        assert (await client.get(via + "server/hydrakit/status", headers=auth)).status == 403
        assert len(seen) == n and p["host"] == "127.0.0.1"
