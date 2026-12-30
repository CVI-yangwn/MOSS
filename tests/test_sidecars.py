import pytest

from moss.services import sidecar_jobs


def test_moss_whoami_resolves_tmux_identity(monkeypatch):
    mcp_server = pytest.importorskip(
        "moss.mcp_server",
        reason="requires the `mcp` package (installed in the MOSS runtime venv)",
    )
    monkeypatch.setenv("CC_TMUX_NAME", "btw-verify-codex")
    monkeypatch.setenv("CC_AGENT_TYPE", "codex")
    monkeypatch.setattr(mcp_server, "_api", lambda method, path, body=None: [{
        "sessionId": "019f-test", "localSessionId": "019f-test",
        "globalSessionId": "local:codex:019f-test", "harness": "codex",
        "tmuxSession": "btw-verify-codex", "cwd": "/tmp",
        "ownerUserId": "user:alice", "ownerUsername": "alice",
    }])

    identity = mcp_server._self_identity()

    assert identity["success"] is True
    assert identity["globalSessionId"] == "local:codex:019f-test"
    assert identity["tmuxSession"] == "btw-verify-codex"


def test_moss_whoami_uses_pi_native_id_and_controlled_session_hint(monkeypatch):
    mcp_server = pytest.importorskip(
        "moss.mcp_server",
        reason="requires the `mcp` package (installed in the MOSS runtime venv)",
    )
    monkeypatch.delenv("CC_TMUX_NAME", raising=False)
    monkeypatch.delenv("CC_AGENT_TYPE", raising=False)
    monkeypatch.setenv("PI_SESSION_ID", "pi-native")
    monkeypatch.setenv("MOSS_SESSION_HINT", "local:dell-pi:tmux:moss")
    paths = []

    def fake_api(method, path, body=None):
        paths.append(path)
        if "/context?" in path:
            return {"success": True, "groups": [{"id": "grp_x", "name": "gossip"}], "group": {"name": "gossip"}}
        return [{
            "sessionId": "pi-native", "localSessionId": "pi-native",
            "globalSessionId": "local:dell-pi:pi-native", "harness": "dell-pi",
            "tmuxSession": "moss:0.0", "cwd": "/tmp",
        }]

    monkeypatch.setattr(mcp_server, "_api", fake_api)

    identity = mcp_server._self_identity()

    assert identity["success"] is True
    assert identity["localSessionId"] == "pi-native"
    assert identity["harness"] == "dell-pi"
    assert identity["group"]["name"] == "gossip"
    assert paths[0] == "/api/agent/sessions?harness=dell-pi"


def test_message_owner_isolation_and_completion_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(sidecar_jobs, "_DB_PATH", str(tmp_path / "messages.sqlite3"))

    message = sidecar_jobs.add_message(
        owner_id="user:alice", request_id="req-1", sender_session_id="a",
        recipient_session_id="b", body="reply", reply_to="root",
    )
    newer = sidecar_jobs.add_message(
        owner_id="user:alice", request_id="req-2", sender_session_id="a",
        recipient_session_id="b", body="second",
    )
    assert sidecar_jobs.list_messages("user:alice", reply_to="root")[0]["message_id"] == message["message_id"]
    assert sidecar_jobs.complete_latest_message("b", "too early") is None
    assert sidecar_jobs.mark_latest_message_working("b")["message_id"] == message["message_id"]
    completed = sidecar_jobs.complete_latest_message("b", "finished")
    assert completed["message_id"] == message["message_id"]
    assert completed["status"] == "done"
    assert completed["result"] == "finished"
    assert completed["completed_at"]
    assert sidecar_jobs.mark_latest_message_working("b")["message_id"] == newer["message_id"]
    assert sidecar_jobs.complete_latest_message("b", "second finished")["message_id"] == newer["message_id"]
    assert sidecar_jobs.complete_latest_message("b", "duplicate") is None
    assert sidecar_jobs.list_messages("user:bob") == []
