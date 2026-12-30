import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from moss import access_gate as ag

TOKEN = "t0ken-for-tests"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("MOSS_ACCESS_TOKEN", TOKEN)
    monkeypatch.delenv("MOSS_ACCESS_GATE", raising=False)
    ag._failures.clear()

    async def hello(request):
        return JSONResponse({"ok": True})

    async def ws(websocket):
        await websocket.accept()
        await websocket.send_text("hi")
        await websocket.close()

    app = Starlette(routes=[Route("/api/x", hello), Route("/mcp", hello), WebSocketRoute("/ws", ws)])
    app.add_middleware(ag.AccessGate)
    # TestClient's peer is not a loopback address, so this is a remote request.
    return TestClient(app, follow_redirects=False)


def test_remote_request_without_token_is_rejected(client):
    r = client.get("/api/x")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")


def test_browser_gets_a_login_page(client):
    r = client.get("/", headers={"accept": "text/html"})
    assert r.status_code == 200 and "访问令牌" in r.text


def test_header_and_bearer_tokens_pass(client):
    assert client.get("/api/x", headers={"X-MOSS-Token": TOKEN}).status_code == 200
    assert client.get("/api/x", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert client.get("/api/x", headers={"X-MOSS-Token": "nope"}).status_code == 401


def test_login_sets_cookie_and_cookie_passes(client):
    bad = client.post("/__moss_login", data={"token": "wrong", "next": "/"})
    assert bad.status_code == 401
    ok = client.post("/__moss_login", data={"token": TOKEN, "next": "/api/x"})
    assert ok.status_code == 303 and ok.headers["location"] == "/api/x"
    assert "moss_access" in ok.headers["set-cookie"] and "HttpOnly" in ok.headers["set-cookie"]
    assert TOKEN not in ok.headers["set-cookie"]  # the cookie is derived, not the token
    assert client.get("/api/x").status_code == 200  # the client kept the cookie


def test_next_cannot_leave_the_site(client):
    r = client.post("/__moss_login", data={"token": TOKEN, "next": "//evil.example/x"})
    assert r.headers["location"] == "/"


def test_one_time_token_link_sets_cookie_and_strips_token(client):
    r = client.get("/api/x?token=" + TOKEN + "&a=1")
    assert r.status_code == 303 and r.headers["location"] == "/api/x?a=1"
    assert "token=" not in r.headers["location"]


def test_websocket_needs_the_token(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws"):
            pass
    with client.websocket_connect("/ws", headers={"X-MOSS-Token": TOKEN}) as ws:
        assert ws.receive_text() == "hi"


def test_mcp_keeps_its_own_auth(client):
    assert client.get("/mcp").status_code == 200  # the MCP layer applies its bearer check


def test_repeated_failures_are_rate_limited(client):
    for _ in range(ag._MAX_FAILURES):
        client.post("/__moss_login", data={"token": "x"})
    assert client.post("/__moss_login", data={"token": TOKEN}).status_code == 429


def test_gate_can_be_turned_off(client, monkeypatch):
    monkeypatch.setenv("MOSS_ACCESS_GATE", "off")
    assert client.get("/api/x").status_code == 200


def test_proxy_headers_defeat_the_local_exemption():
    scope = {"client": ("127.0.0.1", 1), "headers": []}
    assert ag._is_local(scope, ag._headers(scope))
    scope = {"client": ("127.0.0.1", 1), "headers": [(b"x-forwarded-for", b"8.8.8.8")]}
    assert not ag._is_local(scope, ag._headers(scope))
