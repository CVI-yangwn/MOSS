import asyncio
import base64
import hashlib
import json
import sqlite3
import stat
import subprocess
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from moss import ownership, session_manager
from moss.api import agent as api
from moss.auth import CurrentUser
from moss.services import agent_sessions as service
from moss.services import claude_headless, takeover


ACTOR = CurrentUser("user:alice", "alice", True)
PARENT_ID = "12345678-1234-1234-1234-123456789abc"


def write_records(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(json.dumps(record, ensure_ascii=False).encode() + b"\r\n" for record in records))
    return path


def codex(text):
    return {"type": "response_item", "payload": {"type": "message", "role": "user",
            "content": [{"type": "input_text", "text": text}]}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "moss home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    history = write_records(tmp_path / "sessions" / "source.jsonl", [
        {"type": "session_meta", "payload": {"id": "source"}}, codex("原始要求"),
    ])
    meta = {"sessionId": "source", "harness": "codex", "cwd": str(workspace), "jsonlPath": str(history),
            "ownerUserId": ACTOR.user_id, "alive": True, "status": "running", "runtimeStatus": "idle"}
    launches = []
    families = []

    def launch(user, name, work_dir, resume, dangerous, harness, prompt, fork_id, fork_parent_id):
        launches.append(dict(user=user, name=name, cwd=work_dir, resume=resume, dangerous=dangerous,
                             harness=harness, prompt=prompt, fork_id=fork_id, parent=fork_parent_id))
        return {"success": True, "name": name, "harness": harness}

    monkeypatch.setenv("MOSS_HOME", str(home))
    monkeypatch.setenv("MOSS_UPLOAD_DIR", str(uploads))
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(service, "_SESSION_ID_CACHE", {})
    monkeypatch.setattr(service, "get_agent_session", lambda *_: meta)
    monkeypatch.setattr(service, "can_read_session", lambda *_: True)
    monkeypatch.setattr(service, "can_manage_session", lambda *_: True)
    monkeypatch.setattr(service, "create_agent_session", launch)
    monkeypatch.setattr(service, "_cross_fork_name", lambda *_: "new-pane")
    monkeypatch.setattr(service, "_wait_for_fork_process", lambda *_: True)
    monkeypatch.setattr(service, "_wait_for_native_fork_identity", lambda *_: {"sessionId": "child"})
    monkeypatch.setattr(service, "register_fork_family_member", lambda user, **kwargs: families.append(kwargs))
    monkeypatch.setattr(session_manager, "kill_tmux_session", lambda *_: pytest.fail("must not kill a pane"))
    monkeypatch.setattr(claude_headless, "is_headless_session", lambda *_: False)
    monkeypatch.setattr(takeover, "global_activity", {})
    monkeypatch.setattr(api, "current_user", lambda _: ACTOR)
    monkeypatch.setattr(api, "_FORK_DEDUPE", {})
    return SimpleNamespace(home=home, uploads=uploads, history=history, meta=meta, launches=launches,
                           families=families, workspace=workspace)


def handoff(env, target="claude", actor=ACTOR, note=""):
    return service.fork_agent_session(actor, env.meta["sessionId"], env.meta["harness"], prompt=note,
                                      fork_harness=target, fork_mode="takeover")


def snapshot(env, result):
    assert result["success"], result
    return next(env.home.glob("takeovers/*/" + result["takeover"]["id"]))


def test_long_archive_is_exact_private_and_seekable(env):
    records = [{"type": "session_meta", "payload": {"id": "source"}}, codex("最早的请求")]
    records.extend(codex(f"轮次 {number}") for number in range(215))
    records.extend([
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "tool-42",
                                              "output": "长" * 40000 + "only-in-raw"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_image", "image_url": "data:image/png;base64,AQID"},
            {"type": "input_text", "text": "最新要求" + "文" * 20000}]}},
    ])
    write_records(env.history, records)
    raw = env.history.read_bytes()
    result = handoff(env, note="只核对，不执行")
    folder = snapshot(env, result)
    manifest = json.loads((folder / "manifest.json").read_bytes())
    assert manifest["records"] == len(records) == result["takeover"]["records"]
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in folder.iterdir() if path.is_file())
    assert manifest["files"]["history.jsonl"] == {"bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    assert env.history.read_bytes() == (folder / "history.jsonl").read_bytes() == raw
    for entry in (folder / "index.jsonl").read_text().splitlines():
        line, offset, size, kind, role = json.loads(entry)
        assert json.loads(raw[offset:offset + size]) == records[line - 1]
    summary = (folder / "handoff.md").read_text()
    assert all(text in summary for text in ("最早的请求", "最新要求", "只核对，不执行", "tool-42"))
    assert "only-in-raw" not in summary and len(summary) < 16000
    launch, = env.launches
    assert launch["cwd"] == str(env.workspace) and launch["parent"] == "source"
    assert not launch["dangerous"] and not launch["fork_id"] and not launch["resume"]
    assert str(folder / "handoff.md") in launch["prompt"] and len(launch["prompt"]) < 1024
    for value in (json.dumps(result, ensure_ascii=False), launch["prompt"]):
        assert all(text not in value for text in ("最早的请求", "最新要求", "only-in-raw", "只核对，不执行"))
    assert str(folder) not in json.dumps(result)
    assert result["sessionId"] == "child" and ownership.get_session_owner("child")["user_id"] == ACTOR.user_id
    assert env.families[0]["parent_session_id"] == "source" and env.families[0]["child_session_id"] == "child"
    env.history.write_bytes(b"changed after snapshot")
    assert (folder / "history.jsonl").read_bytes() == raw


def test_second_handoff_links_only_the_same_owners_snapshot(env):
    first = snapshot(env, handoff(env))
    env.meta.update(sessionId="child", harness="claude")
    write_records(env.history, [
        {"sessionId": "child", "type": "user", "message": {"role": "user", "content": env.launches[0]["prompt"]}},
        {"sessionId": "child", "type": "user", "message": {"role": "user", "content": "接着检查"}},
    ])
    second, manifest = takeover.build_snapshot(ACTOR.user_id, env.meta, "claude", "hermes")
    assert manifest["previous"] == first.name and manifest["target"] == "hermes"
    assert f"../{first.name}/handoff.md" in (second / "handoff.md").read_text()
    assert "原始要求" not in (second / "history.jsonl").read_text()
    other, manifest = takeover.build_snapshot("user:bob", env.meta, "claude", "codex")
    assert manifest["previous"] is None and "不能继续回溯" in (other / "handoff.md").read_text()


def test_codex_native_parent_and_event_only_records(env):
    ancestor = write_records(env.history.parent / "moss-fork-sources" / PARENT_ID / f"rollout-test-{PARENT_ID}.jsonl", [
        {"type": "session_meta", "payload": {"id": PARENT_ID}},
        {"type": "event_msg", "payload": {"type": "user_message", "message": "父分支目标"}},
    ])
    write_records(env.history, [
        {"type": "session_meta", "payload": {"id": "source", "forked_from_id": PARENT_ID}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "进度"}},
    ])
    folder = snapshot(env, handoff(env))
    assert (folder / PARENT_ID / "history.jsonl").read_bytes() == ancestor.read_bytes()
    assert (folder / "history.jsonl").read_bytes() == env.history.read_bytes()
    assert "父分支目标" in (folder / "handoff.md").read_text()


def test_attachments_only_copy_named_regular_uploads_from_user_text(env):
    image = env.uploads / "1799999999_01234567.png"
    image.write_bytes(b"image")
    other = env.uploads / "1799999999_01234568.png"
    other.write_bytes(b"not a user attachment")
    link = env.uploads / "1799999999_01234569.pdf"
    link.symlink_to(other)
    missing = env.uploads / "1799999999_0123456a.pdf"
    write_records(env.history, [
        {"type": "session_meta", "payload": {"id": "source"}}, codex(f"@{image} {link}\n{missing}"),
        {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": str(other)}},
    ])
    result = handoff(env)
    attachments = snapshot(env, result) / "attachments"
    assert list(attachments.iterdir()) == [attachments / image.name]
    assert (attachments / image.name).read_bytes() == image.read_bytes()
    assert any("附件" in warning for warning in result["takeover"]["warnings"])


def test_hermes_exports_only_source_rows_including_rewound_and_blobs(env, tmp_path):
    database = tmp_path / "shared.db"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE messages (id INTEGER, session_id TEXT, role TEXT, content TEXT, active INTEGER, extra BLOB)")
        connection.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?)", [
            (1, "source", "user", "当前请求", 1, None), (2, "different", "user", "不属于当前会话", 1, None),
            (3, "source", "assistant", "已撤回", 0, b"\x01\x02"),
        ])
    env.meta.update(harness="hermes", hermesDbPath=str(database))
    folder = snapshot(env, handoff(env))
    records = [json.loads(line) for line in (folder / "history.jsonl").read_bytes().splitlines()]
    assert [item["id"] for item in records] == [1, 3]
    assert base64.b64decode(records[1]["extra"]["$base64"]) == b"\x01\x02"
    assert "已撤回" not in (folder / "handoff.md").read_text()


def test_agy_transcript_and_native_steps(env, tmp_path):
    transcript = write_records(tmp_path / "brain" / PARENT_ID / "logs" / "transcript.jsonl", [
        {"type": "USER_INPUT", "step_index": 1, "content": "目标 <truncated 120 bytes>", "conversation_id": PARENT_ID},
    ])
    db_dir = tmp_path / "conversations"
    db_dir.mkdir()
    with sqlite3.connect(db_dir / f"{PARENT_ID}.db") as connection:
        connection.execute("CREATE TABLE steps (idx INTEGER, step_type INTEGER, step_payload BLOB)")
        connection.execute("INSERT INTO steps VALUES (1, 14, ?)", (b"\x08\x01",))
    env.meta.update(sessionId=PARENT_ID, harness="agy", jsonlPath=str(transcript))
    folder = snapshot(env, handoff(env))
    assert (folder / "history.jsonl").read_bytes() == transcript.read_bytes()
    assert json.loads((folder / "steps.jsonl").read_bytes())["step_payload"] == {"$base64": "CAE="}
    assert "截断标记" in (folder / "handoff.md").read_text()


def test_agy_database_only_can_be_replayed(env, tmp_path):
    transcript = tmp_path / "brain" / PARENT_ID / "logs" / "transcript.jsonl"
    db_dir = tmp_path / "conversations"
    db_dir.mkdir()
    with sqlite3.connect(db_dir / f"{PARENT_ID}.db") as connection:
        connection.execute("CREATE TABLE steps (idx INTEGER, step_type INTEGER, step_payload BLOB, status INTEGER)")
        connection.execute("INSERT INTO steps VALUES (1, 14, ?, 3)", (b"\x9a\x01\x07\x12\x05hello",))
    env.meta.update(sessionId=PARENT_ID, harness="agy", jsonlPath=str(transcript))
    folder = snapshot(env, handoff(env))
    record = json.loads((folder / "history.jsonl").read_bytes())
    assert record["status"] == 3 and record["decoded"]["content"] == "hello"
    assert "hello" in (folder / "handoff.md").read_text()


def test_git_index_and_worktree_are_separately_recoverable(env, monkeypatch):
    def git(*args):
        return subprocess.run(["git", *args], cwd=env.workspace, check=True, capture_output=True).stdout

    git("init", "-q")
    tracked = env.workspace / "tracked.txt"
    tracked.write_text("staged\n")
    git("add", "tracked.txt")
    tracked.write_text("unstaged\n")
    (env.workspace / "scratch.txt").write_text("not for export")
    before = git("status", "--porcelain")
    folder = snapshot(env, handoff(env))
    assert git("status", "--porcelain") == before == (folder / "status.txt").read_bytes()
    assert "+staged" in (folder / "staged.patch").read_text()
    assert "+unstaged" in (folder / "changes.patch").read_text()
    assert all(b"not for export" not in path.read_bytes() for path in folder.iterdir() if path.is_file())
    monkeypatch.setenv("MOSS_HOME", str(env.workspace / "moss"))
    assert not handoff(env)["success"] and not list(env.workspace.rglob("history.jsonl"))


def test_changes_during_copy_fail_closed(env, monkeypatch):
    original = takeover._Index.add

    def change_source(index, record, line, offset, size, stream):
        original(index, record, line, offset, size, stream)
        if line == 1:
            with env.history.open("ab") as output:
                output.write(b'{}\n')

    monkeypatch.setattr(takeover._Index, "add", change_source)
    result = handoff(env)
    assert not result["success"] and "正在变化" in result["error"]
    assert not env.launches and not list(env.home.glob("takeovers/*/*"))


@pytest.mark.parametrize("reason", ["anonymous", "read", "manage", "busy", "working", "missing", "stale", "partial",
                                    "placeholder", "empty", "cwd", "same", "unknown", "remote", "note"])
def test_unsafe_or_unavailable_sources_never_launch(env, reason, monkeypatch):
    actor = ACTOR
    target = "claude"
    if reason == "anonymous":
        actor = CurrentUser(ACTOR.user_id, ACTOR.username, False)
    elif reason in ("read", "manage"):
        monkeypatch.setattr(service, f"can_{reason}_session", lambda *_: False)
    elif reason == "busy":
        env.meta["runtimeStatus"] = "busy"
    elif reason == "working":
        takeover.global_activity["codex:source"] = "working"
    elif reason == "missing":
        env.history.unlink()
    elif reason == "stale":
        env.meta["sessionId"] = "wrong-thread"
    elif reason == "partial":
        with env.history.open("ab") as stream:
            stream.write(b'{"type":')
    elif reason == "placeholder":
        env.meta["sessionId"] = "tmux:pending"
    elif reason == "empty":
        write_records(env.history, [{"type": "session_meta", "payload": {"id": "source"}}])
    elif reason == "cwd":
        env.meta["cwd"] = ""
    elif reason == "remote":
        env.meta["fleetNodeId"] = "remote"
    elif reason in ("same", "unknown"):
        target = "codex" if reason == "same" else "unknown"
    result = handoff(env, target, actor, "文" * 2001 if reason == "note" else "")
    assert not result["success"] and not env.launches and not list(env.home.glob("takeovers/*/*"))
    if reason in ("anonymous", "read", "manage"):
        assert result["error"] == "Forbidden"


def test_failed_create_removes_only_its_snapshot(env, monkeypatch):
    first = snapshot(env, handoff(env))
    monkeypatch.setattr(service, "create_agent_session", lambda *args, **kwargs: {"success": False, "error": "not configured"})
    assert handoff(env)["error"] == "not configured"
    assert list(first.parent.iterdir()) == [first]


def test_unknown_identity_never_selects_or_registers_a_guessed_child(env, monkeypatch):
    monkeypatch.setattr(service, "_wait_for_native_fork_identity", lambda *_: None)
    result = handoff(env)
    assert result["success"] and result["pendingThread"] and "sessionId" not in result and not env.families
    assert (snapshot(env, result) / "handoff.md").exists()


def test_startup_failure_never_claims_a_ready_child_or_stops_the_source(env, monkeypatch):
    monkeypatch.setattr(service, "_wait_for_fork_process", lambda *_: False)
    result = handoff(env)
    assert not result["success"] and result["startupFailed"] and result["name"] == "new-pane"
    assert not env.families and len(env.launches) == 1
    assert env.history.exists() and list(env.home.rglob("handoff.md"))


def test_foreign_child_is_never_reassigned_or_auto_selected(env):
    ownership.set_session_owner("child", CurrentUser("user:bob", "bob", True))
    result = handoff(env)
    assert not result["success"] and result["identityFailed"] and not env.families
    assert "sessionId" not in result and ownership.get_session_owner("child")["user_id"] == "user:bob"


def test_headless_claude_uses_the_exact_private_stream_even_when_offline(env, monkeypatch):
    stream = write_records(env.home / "claude-headless-history" / "source.jsonl", [
        {"type": "user", "message": {"role": "user", "content": "上个任务"}},
        {"type": "result", "session_id": "source", "is_error": True, "result": "quota exhausted"},
    ])
    monkeypatch.setattr(claude_headless, "_history_path", lambda _: stream)
    env.meta.update(harness="claude", headless=True, alive=False, runtimeStatus="working")
    folder = snapshot(env, handoff(env, "codex"))
    assert (folder / "history.jsonl").read_bytes() == stream.read_bytes()


def test_api_retry_reuses_exact_snapshot_and_child(env):
    async def submit():
        async def receive():
            body = {"requestId": "same", "forkHarness": "claude", "forkMode": "takeover", "prompt": "只读核对"}
            return {"type": "http.request", "body": json.dumps(body).encode()}
        request = Request({"type": "http", "method": "POST", "headers": []}, receive)
        response = await api.fork_session("source", request, harness="codex")
        assert response.status_code == 200
        return json.loads(response.body)

    first = asyncio.run(submit())
    second = asyncio.run(submit())
    assert len(env.launches) == 1 and second["deduped"] and first["takeover"] == second["takeover"]
    assert "只读核对" in (snapshot(env, first) / "handoff.md").read_text()
