import json
import os
from dataclasses import replace

import pytest

from moss import session_manager as sm
from moss.agent_bridge import builtin
from moss.agent_bridge.base import AgentSessionCreate
from moss.services import agent_sessions as service
from moss.services import harness_converter
from moss.auth import CurrentUser

SID = "12345678-1234-1234-1234-123456789abc"


def rollout(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"type": "session_meta", "payload": {"id": SID, "session_id": SID}}) + "\n")
    return path


def test_codex_upgrades_hardlink_and_refreshes(tmp_path):
    source = rollout(tmp_path / "source.jsonl")
    target = tmp_path / "target.jsonl"
    os.link(source, target)
    assert sm._materialize_codex_owner_rollout(str(source), str(target), SID)["success"]
    assert not os.path.samefile(source, target)
    snapshot = target.read_text()
    with source.open("a") as stream:
        stream.write('{"type":"event_msg"}\n')
    assert target.read_text() == snapshot
    assert sm._materialize_codex_owner_rollout(str(source), str(target), SID)["success"]
    assert target.read_text() == source.read_text()


def test_snapshot_copy_failure_keeps_target_and_cleans_temp(tmp_path, monkeypatch):
    source = rollout(tmp_path / "source.jsonl")
    target = tmp_path / "target.jsonl"
    target.write_text("old")
    def fail(src, dest):
        with open(dest, "w") as stream:
            stream.write("partial")
        raise OSError("copy failed")
    monkeypatch.setattr(sm.shutil, "copy2", fail)
    with pytest.raises(OSError):
        sm._atomic_history_snapshot(str(source), str(target))
    assert target.read_text() == "old"
    assert not list(tmp_path.glob("*.tmp-*"))


def test_snapshot_changing_source_fails_closed(tmp_path, monkeypatch):
    source = rollout(tmp_path / "source.jsonl")
    target = tmp_path / "target.jsonl"
    target.write_text("old")
    original = sm.shutil.copy2
    def changing(src, dest):
        original(src, dest)
        with open(src, "a") as stream:
            stream.write("x")
    monkeypatch.setattr(sm.shutil, "copy2", changing)
    with pytest.raises(OSError, match="changed"):
        sm._atomic_history_snapshot(str(source), str(target))
    assert target.read_text() == "old"


def test_claude_refresh_exact_source_and_fail_closed(tmp_path, monkeypatch):
    source = rollout(tmp_path / "authorized.jsonl")
    owner = tmp_path / "owner"
    monkeypatch.setattr("moss.agent_secrets.owner_harness_home", lambda *args: str(owner))
    monkeypatch.setattr(sm, "_safe_jsonl_path", lambda *args: pytest.fail("must not rediscover"))
    spec = AgentSessionCreate(cwd=str(tmp_path), fork_session_id=SID, owner_user_id="bob",
                              fork_source_jsonl_path=str(source), fork_source_session_id=SID)
    first_id = builtin.ClaudeHarness._sync_claude_source_for_fork(spec)
    target = owner / "projects" / sm.cwd_to_slug(str(tmp_path)) / f"{first_id}.jsonl"
    first_snapshot = target.read_text()
    source.write_text(json.dumps({"sessionId": SID, "text": "fresh"}) + "\n")
    second_id = builtin.ClaudeHarness._sync_claude_source_for_fork(spec)
    assert first_id != second_id
    assert target.read_text() == first_snapshot
    second = owner / "projects" / sm.cwd_to_slug(str(tmp_path)) / f"{second_id}.jsonl"
    assert json.loads(second.read_text())["text"] == "fresh"
    monkeypatch.setattr(builtin, "create_tmux_session", lambda *args, **kwargs: pytest.fail("must not launch"))
    monkeypatch.setattr(sm, "_atomic_history_snapshot", lambda *args: (_ for _ in ()).throw(OSError("denied")))
    result = builtin.ClaudeHarness().create_session(spec)
    assert not result.success and "denied" in result.error
    assert target.read_text() == first_snapshot


@pytest.mark.parametrize("harness", [builtin.CodexHarness])
def test_native_creation_uses_bound_source(tmp_path, monkeypatch, harness):
    source = rollout(tmp_path / "authorized.jsonl")
    spec = AgentSessionCreate(cwd=str(tmp_path), fork_session_id=SID,
                              fork_source_jsonl_path=str(source), fork_source_session_id=SID)
    captured = {}
    monkeypatch.setattr(builtin, "get_codex_session_metadata", lambda *a, **k: pytest.fail("rediscovery"))
    def prepare(sid, meta, owner, *, for_fork=False):
        assert for_fork
        captured.update(meta)
        return {"success": True, "historyPath": str(source), "forkSessionId": SID}
    monkeypatch.setattr(builtin, "prepare_codex_owner_history", prepare)
    def launch(*args, **kwargs):
        captured["fork"] = args[8]
        captured["snapshot"] = kwargs.get("fork_source_jsonl_path")
        return {"success": True}
    monkeypatch.setattr(builtin, "create_tmux_session", launch)
    assert harness().create_session(spec).success
    if harness is builtin.CodexHarness:
        assert captured["jsonlPath"] == str(source)
        assert captured["fork"] == SID
        assert captured["snapshot"] == str(source)
    else:
        assert captured["fork"] == str(source)
    assert not harness().create_session(replace(spec, fork_source_jsonl_path=str(tmp_path / "missing"))).success


def test_service_binds_authorized_metadata(tmp_path, monkeypatch):
    source = rollout(tmp_path / "authorized.jsonl")
    user = CurrentUser("bob", "bob", True)
    meta = {"sessionId": SID, "localSessionId": SID, "harness": "claude", "cwd": str(tmp_path),
            "jsonlPath": str(source), "capabilities": {"fork": True}}
    monkeypatch.setattr(service, "get_agent_session", lambda *args: meta)
    monkeypatch.setattr(service, "can_read_session", lambda *args: True)
    captured = {}
    def create(*args, **kwargs):
        captured.update(kwargs)
        return {"success": False, "error": "test stop before launch"}
    monkeypatch.setattr(service, "create_agent_session", create)
    service.fork_agent_session(user, SID, "claude")
    assert captured["fork_source_jsonl_path"] == str(source)
    assert captured["fork_source_session_id"] == SID
    source.unlink()
    captured.clear()
    assert not service.fork_agent_session(user, SID, "claude")["success"]
    assert not captured


def test_fast_fork_embeds_authorized_snapshot_no_curl(tmp_path, monkeypatch):
    source = rollout(tmp_path / "authorized.jsonl")
    meta = {"jsonlPath": str(source), "cwd": str(tmp_path)}
    conv = harness_converter.Conversation(messages=[harness_converter.ConversationMessage("user", "private task")])
    monkeypatch.setattr(harness_converter, "extract_conversation", lambda harness, path: conv if path == str(source) else pytest.fail("wrong source"))
    captured = {}
    def create(*args, **kwargs):
        captured["prompt"] = args[6]
        return {"success": True}
    monkeypatch.setattr(service, "create_agent_session", create)
    result = service._cross_harness_fork(CurrentUser("bob", "bob", True), meta, "codex", "claude", SID, "test", None, "fast")
    assert result["contextMode"] == "moss-history-snapshot"
    assert "private task" in captured["prompt"]
    assert "curl" not in captured["prompt"]
    assert "/api/" not in captured["prompt"]
    source.unlink()
    assert not service._cross_harness_fork(CurrentUser("bob", "bob", True), meta, "codex", "claude", SID, "test", None, "fast")["success"]


def test_codex_history_includes_only_private_parent_snapshot(tmp_path):
    sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    sessions = tmp_path / "sessions"
    snapshot = sessions / "moss-fork-sources" / sid / f"rollout-2026-10-12T00-00-00-{sid}.jsonl"
    snapshot.parent.mkdir(parents=True)
    message = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "PRIVATE_CONTEXT"}]}}
    snapshot.write_text(json.dumps(message) + "\n")
    child = sessions / "child.jsonl"
    child.write_text(json.dumps({"type": "session_meta", "payload": {"forked_from_id": sid}}) + "\n")
    assert "PRIVATE_CONTEXT" in json.dumps(sm.parse_codex_history(str(child), 0))
    snapshot.unlink()
    assert sm.parse_codex_history(str(child), 0) == []
