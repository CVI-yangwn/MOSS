"""Streamable-HTTP MCP transport: auth, owner isolation, endpoint advertisement.

Needs the `mcp` package (present in the MOSS runtime venv, not in the bare test
environment); everything here is skipped without it, like test_mcp_server.py.
"""

import contextlib

import pytest

pytest.importorskip("mcp", reason="requires the `mcp` package (installed in the MOSS runtime venv)")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from moss import mcp_auth, mcp_http, mcp_server  # noqa: E402
from moss.mcp_auth import MCP_PATH  # noqa: E402

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "moss-test", "version": "0"},
    },
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
TOOLS_LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}

_mcp_app = None


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_HOME", str(tmp_path))
    # Owner env fallback must not leak into the request-owner assertions.
    monkeypatch.delenv("CC_OWNER_USER_ID", raising=False)
    monkeypatch.delenv("CC_OWNER_USERNAME", raising=False)
    return tmp_path


@contextlib.asynccontextmanager
async def _lifespan(_app):
    """Enter the MCP app's lifespan, exactly like moss.app does.

    install_mcp copies routes only - the streamable session manager starts in
    the inner app's lifespan, so without this every request raises
    "Task group is not initialized".
    """
    async with _mcp_app.router.lifespan_context(_mcp_app):
        yield


@pytest.fixture
def client():
    """A minimal app wired exactly like moss.app: routes + middleware."""
    global _mcp_app
    app = FastAPI()
    _mcp_app = mcp_http.install_mcp(app)
    app.router.lifespan_context = _lifespan
    app.add_middleware(mcp_http.BearerAuthMiddleware)

    @app.get("/health")
    def health():
        return {"ok": True}

    with TestClient(app) as c:
        yield c


def _post(client, payload, token=None, headers=None):
    hdrs = dict(headers or {})
    hdrs.setdefault("Accept", "application/json, text/event-stream")
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    return client.post(MCP_PATH, json=payload, headers=hdrs)


def _handshake(client, token):
    resp = _post(client, INITIALIZE, token)
    assert resp.status_code == 200, resp.text
    session = resp.headers.get("mcp-session-id")
    assert session
    return {"mcp-session-id": session}


def test_path_matches_what_the_api_advertises(client):
    assert mcp_http.MCP_PATH == MCP_PATH
    # install_mcp copies the SDK's routes onto the host app and returns only a
    # lifespan holder, so check the route where it is actually served.
    assert MCP_PATH in {getattr(r, "path", "") for r in client.app.routes}


def test_missing_token_is_401_with_a_jsonrpc_error(client):
    resp = _post(client, INITIALIZE)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == 'Bearer realm="moss"'
    body = resp.json()
    assert body["error"]["code"] == -32001
    assert "missing bearer token" in body["error"]["message"]


def test_unknown_and_revoked_tokens_are_401(client):
    resp = _post(client, INITIALIZE, "moss-mcp-deadbeef")
    assert resp.status_code == 401
    assert "unknown or revoked token" in resp.json()["error"]["message"]

    token = mcp_auth.get_token("user:alice", "alice")["token"]
    assert _post(client, INITIALIZE, token).status_code == 200

    mcp_auth.revoke_token("user:alice", "alice")
    resp = _post(client, INITIALIZE, token)
    assert resp.status_code == 401
    assert "unknown or revoked token" in resp.json()["error"]["message"]


def test_non_mcp_paths_are_untouched_by_the_middleware(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_valid_token_completes_a_session_and_lists_tools(client):
    token = mcp_auth.get_token("user:alice", "alice")["token"]
    headers = _handshake(client, token)

    init = _post(client, INITIALIZE, token)
    assert init.json()["result"]["serverInfo"]["name"] == "moss"

    listed = _post(client, TOOLS_LIST, token, headers)
    assert listed.status_code == 200
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert {"moss_list_sessions", "moss_send_ws", "moss_get_session"} <= names


def test_request_owner_comes_from_the_token_not_the_environment(client, monkeypatch):
    """The whole point of the endpoint: identity is the bearer token."""
    monkeypatch.setenv("CC_OWNER_USER_ID", "user:someone-else")
    monkeypatch.setenv("CC_OWNER_USERNAME", "someone-else")

    seen = []

    def fake_api(method, path, body=None):
        seen.append(mcp_server._owner_headers_public())
        return {"success": True, "sessions": []}

    monkeypatch.setattr(mcp_server, "_api", fake_api)

    token = mcp_auth.get_token("user:alice", "alice")["token"]
    headers = _handshake(client, token)
    resp = _post(
        client,
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "moss_list_sessions", "arguments": {}}},
        token,
        headers,
    )
    assert resp.status_code == 200, resp.text
    assert seen, "the tool never reached the MOSS API"
    assert seen[0] == {"X-MOSS-User-Id": "user:alice", "X-MOSS-Username": "alice"}


def test_owner_does_not_leak_between_requests(client, monkeypatch):
    seen = []
    monkeypatch.setattr(
        mcp_server, "_api",
        lambda method, path, body=None: seen.append(mcp_server._owner_headers_public()) or {"success": True},
    )

    for username in ("alice", "someone"):
        token = mcp_auth.get_token(f"user:{username}", username)["token"]
        headers = _handshake(client, token)
        _post(
            client,
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "moss_list_sessions", "arguments": {}}},
            token,
            headers,
        )

    assert [h["X-MOSS-Username"] for h in seen] == ["alice", "someone"]


def test_tool_use_stamps_last_used(client):
    record = mcp_auth.get_token("user:alice", "alice")
    _handshake(client, record["token"])
    stored = mcp_auth.verify_token(record["token"])
    assert stored["last_used_at"] > 0


def test_connect_endpoint_advertises_a_usable_config(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from moss.api import mcp as mcp_api

    monkeypatch.setenv("MOSS_HOME", str(tmp_path))
    app = FastAPI()
    app.include_router(mcp_api.router)
    headers = {"X-MOSS-User-Id": "user:alice", "X-MOSS-Username": "alice"}

    with TestClient(app) as c:
        monkeypatch.setenv("MOSS_PUBLIC_URL", "http://10.1.2.3:8602/")
        payload = c.get("/api/mcp/connect", headers=headers).json()

        assert payload["endpoint"] == "http://10.1.2.3:8602/mcp"
        assert payload["authorization"] == f"Bearer {payload['token']}"
        assert payload["token"] not in payload["maskedToken"]
        assert payload["owner"] == {"userId": "user:alice", "username": "alice"}
        assert payload["clientConfig"]["mcpServers"]["moss"]["url"] == payload["endpoint"]
        assert payload["endpoint"] in payload["claudeCommand"]
        assert payload["endpoint"] in payload["curlCheck"]

        tools = {t["name"]: t for t in payload["tools"]}
        assert tools, "no tools advertised"
        assert tools["moss_get_session"]["readOnly"] is True
        assert tools["moss_send_ws"]["readOnly"] is False
        assert all(t["readOnly"] == (t["name"] in mcp_api.READ_ONLY_TOOLS) for t in payload["tools"])
        assert all(t["description"] for t in payload["tools"])

        # Without a configured public URL a localhost Host is rewritten to the
        # machine IP, since that is the address other machines can reach.
        monkeypatch.delenv("MOSS_PUBLIC_URL", raising=False)
        local = c.get("/api/mcp/connect", headers=headers).json()
        assert "/mcp" in local["endpoint"]
        assert not local["endpoint"].startswith(("http://127.0.0.1", "http://localhost"))
        assert local["token"] == payload["token"]  # same owner, same token


def test_rotate_returns_a_different_token_and_kills_the_old_one(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from moss.api import mcp as mcp_api

    monkeypatch.setenv("MOSS_HOME", str(tmp_path))
    app = FastAPI()
    app.include_router(mcp_api.router)
    headers = {"X-MOSS-User-Id": "user:alice", "X-MOSS-Username": "alice"}

    with TestClient(app) as c:
        first = c.get("/api/mcp/connect", headers=headers).json()["token"]
        second = c.post("/api/mcp/token/rotate", headers=headers).json()["token"]

        assert second != first
        assert mcp_auth.verify_token(first) is None
        assert mcp_auth.verify_token(second)["username"] == "alice"

        revoked = c.post("/api/mcp/token/revoke", headers=headers).json()
        assert revoked == {"success": True, "revoked": True}
        assert mcp_auth.verify_token(second) is None
        assert mcp_auth.verify_token(c.get("/api/mcp/connect", headers=headers).json()["token"])
