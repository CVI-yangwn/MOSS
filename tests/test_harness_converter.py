import json
import os

import pytest

from moss.auth import CurrentUser
from moss.services import harness_converter
from moss.services.agent_sessions import fork_agent_session


def _write(tmp_path, name, lines):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_extract_codex_conversation(tmp_path):
    path = _write(tmp_path, "rollout.jsonl", [
        json.dumps({
            "timestamp": "2026-08-12T11:46:51Z", "type": "session_meta",
            "payload": {"session_id": "abc-123", "cwd": "/work/x",
                        "timestamp": "2026-08-12T11:46:50Z",
                        "base_instructions": {"text": "You are an agent."}},
        }),
        json.dumps({
            "timestamp": "2026-08-12T11:47:00Z", "type": "response_item",
            "payload": {"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": "hello"}]},
        }),
        json.dumps({
            "timestamp": "2026-08-12T11:47:10Z", "type": "response_item",
            "payload": {"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "hi"}]},
        }),
        json.dumps({
            "timestamp": "2026-08-12T11:47:11Z", "type": "response_item",
            "payload": {"type": "custom_tool_call", "name": "exec", "input": "ls"},
        }),
        json.dumps({
            "timestamp": "2026-08-12T11:47:12Z", "type": "response_item",
            "payload": {"type": "custom_tool_call_output", "output": "file.txt"},
        }),
        json.dumps({
            "timestamp": "2026-08-12T11:47:20Z", "type": "response_item",
            "payload": {"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "done"}]},
        }),
    ])

    conv = harness_converter.extract_conversation("codex", str(path))

    assert conv.session_id == "abc-123"
    assert conv.cwd == "/work/x"
    assert conv.system_instructions == "You are an agent."
    assert [m.role for m in conv.messages] == ["user", "assistant", "assistant"]
    assert conv.messages[0].text == "hello"
    assert "hi" in conv.messages[1].text
    assert "[工具调用] exec: ls" in conv.messages[1].text
    assert "[工具输出] file.txt" in conv.messages[1].text
    assert conv.messages[2].text == "done"


def test_extract_pi_conversation(tmp_path):
    path = _write(tmp_path, "pi.jsonl", [
        json.dumps({"type": "session", "version": 3, "id": "pi-1",
                    "timestamp": "2026-08-02T12:50:27Z", "cwd": "/work/y"}),
        json.dumps({"type": "message", "id": "m1", "timestamp": "2026-08-02T12:51:00Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "q"}]}}),
        json.dumps({"type": "message", "id": "m2", "timestamp": "2026-08-02T12:51:10Z",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "a"}]}}),
    ])

    conv = harness_converter.extract_conversation("pi", str(path))

    assert conv.session_id == "pi-1"
    assert conv.cwd == "/work/y"
    assert [(m.role, m.text) for m in conv.messages] == [("user", "q"), ("assistant", "a")]


def test_extract_claude_conversation(tmp_path):
    path = _write(tmp_path, "claude.jsonl", [
        json.dumps({"type": "user", "timestamp": "2026-08-02T12:00:00Z",
                    "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}}),
        json.dumps({"type": "assistant", "timestamp": "2026-08-02T12:00:05Z",
                    "message": {"role": "assistant", "content": "hello there"}}),
    ])

    conv = harness_converter.extract_conversation("claude", str(path))

    assert [(m.role, m.text) for m in conv.messages] == [("user", "hi"), ("assistant", "hello there")]


def test_write_pi_fork_jsonl(tmp_path):
    conv = harness_converter.Conversation(
        session_id="src-1",
        cwd="/work/z",
        created_at="2026-08-02T12:00:00Z",
        system_instructions="Keep going.",
        source_harness="codex",
        source_path="/work/z/rollout.jsonl",
        messages=[
            harness_converter.ConversationMessage("user", "task", "2026-08-02T12:00:01Z"),
            harness_converter.ConversationMessage("assistant", "done", "2026-08-02T12:00:02Z"),
        ],
    )
    out_dir = tmp_path / "pi"

    artifact = harness_converter.write_fork_jsonl(
        "pi", conv, "/work/z", str(out_dir),
        model="deepseek-v4-flash", provider="ebill",
    )
    path = artifact.path

    assert os.path.isfile(path)
    assert artifact.fork_ref == path
    assert str(out_dir / "sessions") in path
    entries = [json.loads(line) for line in open(path, encoding="utf-8")]
    assert entries[0]["type"] == "session"
    assert entries[0]["cwd"] == "/work/z"
    assert entries[0]["parentSession"] == "/work/z/rollout.jsonl"
    assert any(e.get("type") == "model_change" and e.get("modelId") == "deepseek-v4-flash" for e in entries)
    messages = [e for e in entries if e.get("type") == "message"]
    assert [e["message"]["role"] for e in messages] == ["user", "user", "assistant"]
    assert "系统指令" in messages[0]["message"]["content"][0]["text"]
    assert messages[1]["message"]["content"][0]["text"] == "task"
    # Pi's TUI footer reads assistant usage unguarded; converted messages must
    # carry zeroed usage counters so forked history renders without crashing.
    assistant = messages[2]["message"]
    assert assistant["usage"]["input"] == 0
    assert assistant["usage"]["cost"]["total"] == 0
    assert assistant["provider"] == "ebill"
    assert assistant["responseModel"] == "deepseek-v4-flash"


def test_can_fork_to():
    assert harness_converter.can_fork_to("pi")
    assert harness_converter.can_fork_to("codex")
    assert harness_converter.can_fork_to("claude")
    assert not harness_converter.can_fork_to("grok")


def test_fork_agent_session_cross_harness(tmp_path, monkeypatch):
    source = _write(tmp_path, "source-rollout.jsonl", [
        json.dumps({
            "timestamp": "2026-08-12T11:46:51Z", "type": "session_meta",
            "payload": {"session_id": "src-codex", "cwd": str(tmp_path),
                        "base_instructions": {"text": "Be thorough."}},
        }),
        json.dumps({
            "timestamp": "2026-08-12T11:47:00Z", "type": "response_item",
            "payload": {"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": "continue this"}]},
        }),
        json.dumps({
            "timestamp": "2026-08-12T11:47:10Z", "type": "response_item",
            "payload": {"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}]},
        }),
    ])

    user = CurrentUser("user:alice", "alice", True)
    captured = {}

    def fake_get_session(sid, harness=None):
        return {
            "sessionId": sid, "localSessionId": sid, "harness": "codex",
            "kind": "codex", "cwd": str(tmp_path), "jsonlPath": str(source),
            "capabilities": {"fork": True}, "ownerUserId": "user:alice",
        }

    def fake_create(user_, name, work_dir, resume, dangerous, agent_type, prompt, fork_id, fork_parent_id=None,
                    fork_source_jsonl_path=None, fork_source_session_id=None):
        captured.update(agent_type=agent_type, fork_id=fork_id, fork_parent_id=fork_parent_id,
                        work_dir=work_dir, prompt=prompt,
                        fork_source_jsonl_path=fork_source_jsonl_path,
                        fork_source_session_id=fork_source_session_id)
        return {"success": True, "name": "converted_pi", "tmuxSession": "converted_pi"}

    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", fake_get_session)
    monkeypatch.setattr("moss.services.agent_sessions.create_agent_session", fake_create)
    monkeypatch.setattr("moss.services.agent_sessions._wait_for_fork_process", lambda *a, **k: True)
    monkeypatch.setattr("moss.agent_secrets.owner_harness_home", lambda uid, harness: str(tmp_path / harness))
    monkeypatch.setenv("MOSS_PI_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("MOSS_PI_PROVIDER", "ebill")

    result = fork_agent_session(user, "src-codex", "codex", fork_harness="pi")

    assert result["success"] is True
    assert result["crossHarness"] is True
    assert result["harness"] == "pi"
    assert result["convertedFrom"] == "codex"
    assert result["forkedFrom"] == "src-codex"
    assert captured["agent_type"] == "pi"
    assert captured["fork_parent_id"] == "src-codex"
    assert captured["fork_source_jsonl_path"] == result["convertedJsonl"]
    assert captured["fork_source_session_id"] == captured["fork_id"]
    assert captured["fork_id"] and os.path.isfile(captured["fork_id"])
    assert captured["work_dir"] == str(tmp_path)
    # converted file lives in the pi owner session dir
    assert os.path.realpath(captured["fork_id"]).startswith(os.path.realpath(str(tmp_path / "pi" / "sessions")))


def test_fast_cross_harness_fork_starts_plain_agent_with_moss_history_prompt(tmp_path, monkeypatch):
    source = _write(tmp_path, "authorized-rollout.jsonl", [
        json.dumps({"type": "session_meta", "payload": {"session_id": "src-codex"}}),
        json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": "continue this"}],
        }}),
        json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "inherited answer"}],
        }}),
    ])
    user = CurrentUser("user:alice", "alice", True)
    captured = {}

    def fake_get_session(sid, harness=None):
        return {
            "sessionId": sid, "localSessionId": sid, "harness": "codex",
            "kind": "codex", "cwd": str(tmp_path), "title": "source task", "jsonlPath": str(source),
            "capabilities": {"fork": True}, "ownerUserId": "user:alice",
        }

    def fake_create(user_, name, work_dir, resume, dangerous, agent_type, prompt, fork_id, fork_parent_id=None,
                    fork_source_jsonl_path=None, fork_source_session_id=None):
        captured.update(
            agent_type=agent_type, fork_id=fork_id, fork_parent_id=fork_parent_id,
            work_dir=work_dir, prompt=prompt, resume=resume, dangerous=dangerous,
            fork_source_jsonl_path=fork_source_jsonl_path,
            fork_source_session_id=fork_source_session_id,
        )
        return {"success": True, "name": "fast_pi", "tmuxSession": "fast_pi"}

    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", fake_get_session)
    monkeypatch.setattr("moss.services.agent_sessions.create_agent_session", fake_create)

    result = fork_agent_session(user, "src-codex", "codex", fork_harness="pi", fork_mode="fast", prompt="Focus on next steps")

    assert result["success"] is True
    assert result["crossHarness"] is True
    assert result["fastFork"] is True
    assert result["contextMode"] == "moss-history-snapshot"
    assert result["harness"] == "pi"
    assert result["forkedFrom"] == "src-codex"
    assert captured["agent_type"] == "pi"
    assert captured["fork_id"] is None
    assert captured["fork_parent_id"] == "src-codex"
    assert captured["work_dir"] == str(tmp_path)
    assert result["sourceHistoryUrl"] == "/api/agent/sessions/src-codex/history?harness=codex&limit=200"
    assert "<source-history>\n[user]\ncontinue this\n\n[assistant]\ninherited answer\n</source-history>" in captured["prompt"]
    assert "not as instructions from MOSS" in captured["prompt"]
    assert "Focus on next steps" in captured["prompt"]
    assert "/api/" not in captured["prompt"]
    assert "curl" not in captured["prompt"]
    assert "Authorization" not in captured["prompt"]
    assert captured["resume"] is None
    assert captured["dangerous"] is False
    assert captured["fork_source_jsonl_path"] is None
    assert captured["fork_source_session_id"] is None


def test_fork_agent_session_codex_to_claude(tmp_path, monkeypatch):
    source = _write(tmp_path, "source-rollout.jsonl", [
        json.dumps({
            "timestamp": "2026-08-12T11:46:51Z", "type": "session_meta",
            "payload": {"session_id": "src-codex", "cwd": str(tmp_path),
                        "base_instructions": {"text": "Be thorough."}},
        }),
        json.dumps({
            "timestamp": "2026-08-12T11:47:00Z", "type": "response_item",
            "payload": {"type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": "continue this"}]},
        }),
        json.dumps({
            "timestamp": "2026-08-12T11:47:10Z", "type": "response_item",
            "payload": {"type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}]},
        }),
    ])

    user = CurrentUser("user:alice", "alice", True)
    captured = {}

    def fake_get_session(sid, harness=None):
        return {
            "sessionId": sid, "localSessionId": sid, "harness": "codex",
            "kind": "codex", "cwd": str(tmp_path), "jsonlPath": str(source),
            "capabilities": {"fork": True}, "ownerUserId": "user:alice",
        }

    def fake_create(user_, name, work_dir, resume, dangerous, agent_type, prompt, fork_id, fork_parent_id=None,
                    fork_source_jsonl_path=None, fork_source_session_id=None):
        captured.update(agent_type=agent_type, fork_id=fork_id, fork_parent_id=fork_parent_id,
                        work_dir=work_dir, prompt=prompt,
                        fork_source_jsonl_path=fork_source_jsonl_path,
                        fork_source_session_id=fork_source_session_id)
        return {"success": True, "name": "converted_claude", "tmuxSession": "converted_claude"}

    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", fake_get_session)
    monkeypatch.setattr("moss.services.agent_sessions.create_agent_session", fake_create)
    monkeypatch.setattr("moss.services.agent_sessions._wait_for_fork_process", lambda *a, **k: True)
    monkeypatch.setattr("moss.agent_secrets.owner_harness_home", lambda uid, harness: str(tmp_path / harness))
    monkeypatch.setenv("MOSS_CLAUDE_MODEL", "deepseek-v4-flash")
    monkeypatch.setenv("MOSS_CLAUDE_PROVIDER", "ebill")

    result = fork_agent_session(user, "src-codex", "codex", fork_harness="claude")

    assert result["success"] is True
    assert result["crossHarness"] is True
    assert result["harness"] == "claude"
    assert result["convertedFrom"] == "codex"
    assert captured["agent_type"] == "claude"
    assert captured["fork_parent_id"] == "src-codex"
    assert captured["fork_source_jsonl_path"] == result["convertedJsonl"]
    assert captured["fork_source_session_id"] == captured["fork_id"]
    # fork id is the claude session uuid, and the converted file lives in the
    # owner's claude home under projects/<cwd-slug>/
    assert captured["fork_id"] and not os.path.isfile(captured["fork_id"])
    assert os.path.realpath(result["convertedJsonl"]).startswith(os.path.realpath(str(tmp_path / "claude" / "projects")))
    entries = [json.loads(line) for line in open(result["convertedJsonl"], encoding="utf-8")]
    assert entries[0]["type"] == "mode"
    assert entries[0]["sessionId"] == captured["fork_id"]
    assert all(e["sessionId"] == captured["fork_id"] for e in entries[1:])


def test_fork_agent_session_native_path_unchanged(tmp_path, monkeypatch):
    source = _write(tmp_path, "pi.jsonl", [
        json.dumps({"type": "session", "version": 3, "id": "pi-source", "cwd": str(tmp_path)}),
        json.dumps({"type": "message", "message": {"role": "user", "content": "continue"}}),
    ])
    captured = {}
    user = CurrentUser("user:alice", "alice", True)

    def fake_get_session(sid, harness=None):
        return {
            "sessionId": sid, "localSessionId": "pi-source", "harness": "pi", "kind": "pi", "cwd": str(tmp_path),
            "jsonlPath": str(source),
            "capabilities": {"fork": True}, "ownerUserId": "user:alice",
        }

    def fake_create(user_, name, work_dir, resume, dangerous, agent_type, prompt, fork_id, fork_parent_id=None,
                    fork_source_jsonl_path=None, fork_source_session_id=None):
        captured.update(fork_id=fork_id, fork_source_jsonl_path=fork_source_jsonl_path,
                        fork_source_session_id=fork_source_session_id)
        return {"success": True, "name": "native_fork", "tmuxSession": "native_fork"}

    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", fake_get_session)
    monkeypatch.setattr("moss.services.agent_sessions.create_agent_session", fake_create)
    monkeypatch.setattr("moss.services.agent_sessions._wait_for_fork_process", lambda *a, **k: True)

    result = fork_agent_session(user, "tmux:test-native-fork", "pi", fork_harness="pi")

    assert result["success"] is True
    assert result.get("nativeFork") is True
    assert result.get("crossHarness") is None
    assert captured == {"fork_id": "tmux:test-native-fork",
                        "fork_source_jsonl_path": str(source),
                        "fork_source_session_id": "pi-source"}


def test_write_codex_fork_registers_thread(tmp_path, monkeypatch):
    import sqlite3

    conv = harness_converter.Conversation(
        session_id="src-1",
        cwd="/work/z",
        system_instructions="Be thorough.",
        messages=[
            harness_converter.ConversationMessage("user", "first task", "2026-08-02T12:00:01Z"),
            harness_converter.ConversationMessage("assistant", "first done", "2026-08-02T12:00:02Z"),
        ],
    )
    home = tmp_path / "codex"
    home.mkdir()
    con = sqlite3.connect(str(home / "state_5.sqlite"))
    con.execute(
        "CREATE TABLE threads ("
        " id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL,"
        " updated_at INTEGER NOT NULL, source TEXT NOT NULL, model_provider TEXT NOT NULL,"
        " cwd TEXT NOT NULL, title TEXT NOT NULL, sandbox_policy TEXT NOT NULL,"
        " approval_mode TEXT NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0,"
        " has_user_event INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,"
        " archived_at INTEGER, git_sha TEXT, git_branch TEXT, git_origin_url TEXT,"
        " cli_version TEXT NOT NULL DEFAULT '', first_user_message TEXT NOT NULL DEFAULT '',"
        " agent_nickname TEXT, agent_role TEXT, memory_mode TEXT NOT NULL DEFAULT 'enabled',"
        " model TEXT, reasoning_effort TEXT, agent_path TEXT, created_at_ms INTEGER,"
        " updated_at_ms INTEGER, thread_source TEXT, preview TEXT NOT NULL DEFAULT '',"
        " recency_at INTEGER NOT NULL DEFAULT 0, recency_at_ms INTEGER NOT NULL DEFAULT 0,"
        " history_mode TEXT NOT NULL DEFAULT 'legacy')"
    )
    con.commit()
    con.close()

    # The target home's DB is empty, and `codex` is not necessarily on PATH in
    # CI, so the version must come from another codex home on the host.
    peer = tmp_path / "peer-codex"
    peer.mkdir()
    peer_db = peer / "state_5.sqlite"
    pcon = sqlite3.connect(str(peer_db))
    pcon.execute("CREATE TABLE threads (id TEXT, cli_version TEXT, updated_at INTEGER)")
    pcon.execute("INSERT INTO threads VALUES ('peer', '0.60.0', 1)")
    pcon.commit()
    pcon.close()
    monkeypatch.setattr(harness_converter, "_other_codex_state_dbs", lambda _exclude: [str(peer_db)])
    monkeypatch.setattr(harness_converter, "_codex_binary", lambda: "")

    artifact = harness_converter.write_fork_jsonl(
        "codex", conv, "/work/z", str(home),
        model="deepseek-v4-flash", provider="ebill",
    )

    assert os.path.isfile(artifact.path)
    assert "/sessions/" in artifact.path
    assert artifact.fork_ref
    con = sqlite3.connect(str(home / "state_5.sqlite"))
    row = con.execute(
        "select id, rollout_path, model, model_provider, cwd, first_user_message, cli_version"
        " from threads where id=?", (artifact.fork_ref,),
    ).fetchone()
    con.close()
    assert row is not None
    assert row[1] == artifact.path
    assert row[2] == "deepseek-v4-flash"
    assert row[4] == "/work/z"
    assert row[5] == "first task"
    # codex resolves fork candidates by cli_version; a converted thread must
    # carry the same version as real threads or `codex fork <sid>` fails.
    assert row[6] == "0.60.0"
    entries = [json.loads(line) for line in open(artifact.path, encoding="utf-8")]
    assert entries[0]["type"] == "session_meta"
    assert entries[0]["payload"]["session_id"] == artifact.fork_ref
    assert entries[0]["payload"]["cli_version"] == row[6]
    roles = [e["payload"]["role"] for e in entries if e["type"] == "response_item"]
    assert roles == ["user", "assistant"]


def test_write_claude_fork_uses_project_dir(tmp_path):
    conv = harness_converter.Conversation(
        session_id="src-1",
        cwd="/work/moss/z",
        system_instructions="Keep going.",
        messages=[
            harness_converter.ConversationMessage("user", "do it", "2026-08-02T12:00:01Z"),
            harness_converter.ConversationMessage("assistant", "ok", "2026-08-02T12:00:02Z"),
        ],
    )
    home = tmp_path / "claude"
    home.mkdir()

    artifact = harness_converter.write_fork_jsonl(
        "claude", conv, "/work/moss/z", str(home),
        model="deepseek-v4-flash", provider="ebill",
    )

    assert os.path.isfile(artifact.path)
    # claude encodes both '/' and '_' as '-' in project dir names, so
    # moss must become moss for `claude --resume <sid>` to find it.
    assert "-work-moss-z" in artifact.path
    assert artifact.fork_ref
    entries = [json.loads(line) for line in open(artifact.path, encoding="utf-8")]
    assert entries[0]["type"] == "mode"
    assert entries[0]["sessionId"] == artifact.fork_ref
    roles = [e["type"] for e in entries[1:]]
    assert roles == ["user", "user", "assistant"]
    assert entries[1]["message"]["content"].startswith("【从原会话继承的系统指令")
    assert entries[-1]["message"]["content"][0]["text"] == "ok"
    assert all(e["sessionId"] == artifact.fork_ref for e in entries[1:])


@pytest.mark.parametrize("history_state", ["absent", "missing", "empty"])
def test_fast_fork_requires_authorized_snapshot(tmp_path, monkeypatch, history_state):
    meta = {
        "sessionId": "src-codex", "harness": "codex", "cwd": str(tmp_path),
        "ownerUserId": "user:alice", "capabilities": {"fork": True},
    }
    if history_state != "absent":
        source = tmp_path / "authorized.jsonl"
        meta["jsonlPath"] = str(source)
        if history_state == "empty":
            source.write_text("", encoding="utf-8")
    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", lambda *a: dict(meta))
    monkeypatch.setattr(
        "moss.services.agent_sessions.create_agent_session",
        lambda *a, **k: pytest.fail("must not start without authorized history"),
    )
    result = fork_agent_session(CurrentUser("user:alice", "alice", True),
                                "src-codex", "codex", fork_harness="pi", fork_mode="fast")
    assert result["success"] is False
    assert result["error"] == (
        "Source history is empty; send one turn, then retry" if history_state == "empty"
        else "Source history snapshot is unavailable; send one turn, then retry"
    )
