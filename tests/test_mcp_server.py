import json

import pytest

mcp_server = pytest.importorskip(
    "moss.mcp_server",
    reason="requires the `mcp` package (installed in the MOSS runtime venv)",
)


def _loads(text):
    return json.loads(text)


def test_mcp_create_session_configures_harness_then_creates(monkeypatch):
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path, body))
        if path == "/api/settings/agents":
            return {"ok": True}
        if path == "/api/agent/sessions":
            return {"success": True, "sessionId": "tmux:mcp-pi", "name": "mcp-pi"}
        raise AssertionError(path)

    monkeypatch.setattr(mcp_server, "_api", fake_api)

    result = _loads(mcp_server.moss_create_session(
        "codex",
        "/tmp/project",
        name="mcp-codex",
        initial_prompt="hello",
        api_base_url="https://codex.example/v1",
        sk="sk-codex",
        model="codex-test",
    ))

    assert result["success"] is True
    assert result["configuredCredentials"] is True
    assert calls[0] == (
        "POST",
        "/api/settings/agents",
        {
            "codex_base_url": "https://codex.example/v1",
            "codex_api_key": "sk-codex",
            "codex_model": "codex-test",
        },
    )
    assert calls[1] == (
        "POST",
        "/api/agent/sessions",
        {
            "agentType": "codex",
            "workDir": "/tmp/project",
            "name": "mcp-codex",
            "resumeSessionId": "",
            "dangerousMode": False,
            "model": "codex-test",
            "prompt": "hello",
        },
    )


def test_mcp_list_sessions_uses_agent_bridge_not_cluster(monkeypatch):
    calls = []

    def fake_api(method, path, body=None):
        calls.append((method, path, body))
        return [
            {
                "sessionId": "tmux:one",
                "harness": "codex",
                "cwd": "/tmp/project",
                "alive": True,
                "lastUserMessage": "x" * 500,
                "api_key": "must-not-leak",
            }
        ]

    monkeypatch.setattr(mcp_server, "_api", fake_api)

    result = _loads(mcp_server.moss_list_sessions("codex"))

    assert calls == [("GET", "/api/agent/sessions?include_dead=false&harness=codex", None)]
    assert result["sessions"][0]["sessionId"] == "tmux:one"
    assert len(result["sessions"][0]["lastUserMessage"]) == 300
    assert "api_key" not in result["sessions"][0]


def test_mcp_ws_and_ui_metadata(monkeypatch):
    monkeypatch.setattr(mcp_server, "MOSS_URL", "http://10.0.0.1:8602")

    ws = _loads(mcp_server.moss_ws_info("abc", "codex"))
    ui = _loads(mcp_server.moss_open_ui("abc", "codex"))

    assert ws["success"] is True
    assert ws["url"] == "ws://10.0.0.1:8602/ws/codex/abc"
    assert ui["resourceUri"] == "ui://moss/session-panel.html"
    assert ui["url"] == "http://10.0.0.1:8602?session=abc&harness=codex"



def test_redact_session_keeps_status_line():
    line = {"model": "Opus 5.5[1m]", "effort": "high", "contextPercent": 44}

    out = mcp_server._redact_session({"sessionId": "s", "statusLine": line, "pid": 42})

    assert out == {"sessionId": "s", "statusLine": line}
