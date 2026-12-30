import json

import pytest

from moss import background_tasks as bt

SID = "44444444-4444-4444-8444-444444444444"


@pytest.fixture(autouse=True)
def _fresh_cache():
    bt._found.clear()
    yield
    bt._found.clear()


def _lines(*records):
    return "\n".join(json.dumps(r, separators=(",", ":")) for r in records) + "\n"  # compact, like Claude Code


def _transcript(tmp_path, out_path):
    bash_use = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "tu1", "name": "Bash", "input": {"command": "sleep 99 && echo done", "description": "wait"}}]}}
    started = {"type": "user", "timestamp": "2026-11-16T01:00:00Z",
               "message": {"content": [{"type": "tool_result", "tool_use_id": "tu1", "content":
                           f"Command running in background with ID: bg1. Output is being written to: {out_path}"}]}}
    path = tmp_path / f"{SID}.jsonl"
    path.write_text(_lines(bash_use, started))
    return path


def test_running_then_completed(tmp_path, monkeypatch):
    out = tmp_path / "bg1.output"
    out.write_text("hello\n")
    monkeypatch.setattr(bt, "_TMP_ROOT", str(tmp_path))
    path = _transcript(tmp_path, out)
    monkeypatch.setattr(bt, "child_cmdlines", lambda pid: ["zsh -c sleep 99 && echo done"])
    [task] = bt.list_background_tasks(str(path), alive=True, pid=1)
    assert task["status"] == "running" and task["command"].startswith("sleep 99")

    with open(path, "a") as f:
        f.write(_lines({"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-11-16T01:05:00Z",
                        "content": "<task-notification><task-id>bg1</task-id><status>completed</status>"
                                   "<summary>Background command \"sleep\" completed (exit code 0)</summary></task-notification>"}))
    [task] = bt.list_background_tasks(str(path), alive=True, pid=1)
    assert task["status"] == "completed" and task["exitCode"] == 0
    assert bt.read_output(str(path), "bg1")["text"] == "hello\n"


def test_no_notice_and_dead_session_is_stopped_not_running(tmp_path, monkeypatch):
    out = tmp_path / "bg1.output"
    out.write_text("")
    monkeypatch.setattr(bt, "_TMP_ROOT", str(tmp_path))
    path = _transcript(tmp_path, out)
    [task] = bt.list_background_tasks(str(path), alive=False)
    assert task["status"] == "stopped"
    monkeypatch.setattr(bt, "child_cmdlines", lambda pid: [])
    [task] = bt.list_background_tasks(str(path), alive=True, pid=1)
    assert task["status"] == "stopped"


def test_output_outside_the_claude_tmp_dir_is_never_read(tmp_path, monkeypatch):
    secret = tmp_path / "secret.output"
    secret.write_text("nope")
    monkeypatch.setattr(bt, "_TMP_ROOT", str(tmp_path / "claude-root"))
    path = _transcript(tmp_path, secret)
    assert bt.read_output(str(path), "bg1")["missing"] is True


# ---- Codex -------------------------------------------------------------------

def _codex_rollout(tmp_path, lines):
    path = tmp_path / "rollout-codex.jsonl"
    path.write_text("\n".join(json.dumps(r, separators=(",", ":")) for r in lines) + "\n")
    return str(path)


def _call(name, call_id, args, ts):
    return {"timestamp": ts, "type": "response_item", "payload": {
        "type": "function_call", "name": name, "call_id": call_id, "arguments": json.dumps(args)}}


def _out(call_id, text, ts):
    return {"timestamp": ts, "type": "response_item", "payload": {
        "type": "function_call_output", "call_id": call_id, "output": text}}


def test_codex_background_command_lifecycle(tmp_path):
    path = _codex_rollout(tmp_path, [
        _call("exec_command", "c0", {"cmd": "ls"}, "2026-11-17T01:00:00Z"),
        _out("c0", "Chunk ID: a\nWall time: 0.0 seconds\nProcess exited with code 0\nOutput:\nfile\n", "2026-11-17T01:00:01Z"),
        _call("exec_command", "c1", {"cmd": "python train.py --epochs 3"}, "2026-11-17T01:01:00Z"),
        _out("c1", "Chunk ID: b\nWall time: 1.0 seconds\nProcess running with session ID 4242\nOutput:\nstart\n", "2026-11-17T01:01:01Z"),
        _call("write_stdin", "c2", {"session_id": 4242, "chars": ""}, "2026-11-17T01:02:00Z"),
        _out("c2", "Chunk ID: c\nWall time: 5.0 seconds\nProcess running with session ID 4242\nOutput:\n\x1b[32mepoch 1\x1b[0m\n", "2026-11-17T01:02:05Z"),
    ])
    rows = bt.list_codex_background(path, alive=False)
    assert [r["taskId"] for r in rows] == ["4242"]          # the instant `ls` is not a task
    assert rows[0]["command"] == "python train.py --epochs 3"
    assert rows[0]["status"] == "stopped"                   # no live process behind it
    out = bt.read_codex_output(path, "4242")
    assert out["text"] == "start\nepoch 1\n"                # ANSI stripped, chunks joined

    with open(path, "a") as f:
        for rec in (_call("write_stdin", "c3", {"session_id": 4242, "chars": ""}, "2026-11-17T01:03:00Z"),
                    _out("c3", "Chunk ID: d\nWall time: 2.0 seconds\nProcess exited with code 1\nOutput:\nboom\n", "2026-11-17T01:03:02Z")):
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    row = bt.list_codex_background(path, alive=True, pid=0)[0]
    assert row["status"] == "failed" and row["exitCode"] == 1
    assert bt.read_codex_output(path, "4242")["text"].endswith("boom\n")


def test_codex_stdin_for_unknown_session_is_ignored(tmp_path):
    path = _codex_rollout(tmp_path, [
        _call("write_stdin", "c9", {"session_id": 7, "chars": ""}, "2026-11-17T01:00:00Z"),
        _out("c9", "Process running with session ID 7\nOutput:\nx\n", "2026-11-17T01:00:01Z"),
    ])
    assert bt.list_codex_background(path, alive=False) == []
    assert bt.read_codex_output(path, "7") is None
