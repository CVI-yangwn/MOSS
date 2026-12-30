import asyncio
import json

from starlette.requests import Request
from fastapi.responses import JSONResponse

from moss import ownership
from moss.api import auth as auth_api
from moss.auth import CurrentUser, set_auth_cookie


def _request(scheme: str = "http", username: str = "alice", user_id: str = "user:alice") -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/login",
        "headers": [
            (b"x-moss-username", username.encode()),
            (b"x-moss-user-id", user_id.encode()),
        ],
        "server": ("testserver", 443 if scheme == "https" else 80),
        "scheme": scheme,
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def test_auth_cookie_is_not_secure_on_http(monkeypatch):
    monkeypatch.delenv("MOSS_COOKIE_SECURE", raising=False)
    resp = JSONResponse({"ok": True})

    set_auth_cookie(resp, CurrentUser("user:alice", "alice", True), _request("http"))

    cookie = resp.headers["set-cookie"]
    assert "Secure" not in cookie
    assert "SameSite=lax" in cookie


def test_auth_cookie_is_secure_on_https(monkeypatch):
    monkeypatch.delenv("MOSS_COOKIE_SECURE", raising=False)
    resp = JSONResponse({"ok": True})

    set_auth_cookie(resp, CurrentUser("user:alice", "alice", True), _request("https"))

    cookie = resp.headers["set-cookie"]
    assert "Secure" in cookie
    assert "SameSite=none" in cookie


def test_session_pin_auth_routes_are_owner_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))

    body = auth_api.SessionPinBody(key="local:codex:tmux:demo", harness="codex", title="demo")

    add_response = asyncio.run(auth_api.add_session_pin(body, _request()))
    add_payload = json.loads(add_response.body)
    assert add_response.status_code == 200
    assert [pin["key"] for pin in add_payload["pins"]] == ["local:codex:tmux:demo"]

    bob_response = asyncio.run(auth_api.session_pins(_request(username="bob", user_id="user:bob")))
    assert json.loads(bob_response.body)["pins"] == []

    delete_response = asyncio.run(auth_api.delete_session_pin("local:codex:tmux:demo", _request()))
    assert json.loads(delete_response.body)["pins"] == []
