"""Codex's in-TUI fork keeps the pane but changes its native thread UUID."""

import json
import os
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

from moss import session_manager as sm


PARENT = "12345678-1234-1234-1234-123456789abc"
CHILD = "22345678-1234-1234-1234-123456789abc"


def test_same_pane_fork_ignores_stale_parent_and_accepts_child_hook(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    home = tmp_path / "codex"
    home.mkdir()
    monkeypatch.setattr(sm, "_codex_home_of_pane", lambda pid: str(home))
    monkeypatch.setattr(sm, "_codex_process_start_epoch", lambda pid: 100.0)
    marker = tmp_path / ".moss" / "session_hooks" / "codex_panes" / "42.json"
    marker.parent.mkdir(parents=True)
    source = home / "sessions" / "parent.jsonl"
    child = home / "sessions" / "child.jsonl"
    sessions = [
        {"sessionId": PARENT, "jsonlPath": str(source), "startedAt": "1970-01-01T00:02:00Z"},
        {"sessionId": CHILD, "jsonlPath": str(child), "startedAt": "1970-01-01T00:03:00Z",
         "forkParentSessionId": PARENT},
    ]
    marker.write_text(json.dumps({"pane_id": "%42", "session_id": PARENT,
                                  "codex_home": str(home), "ts": "1970-01-01T00:02:30Z"}))
    assert sm._codex_id_from_pane_hook("%42", 101, sessions) is None
    marker.write_text(json.dumps({"pane_id": "%42", "session_id": CHILD,
                                  "codex_home": str(home), "ts": "1970-01-01T00:03:30Z"}))
    assert sm._codex_id_from_pane_hook("%42", 101, sessions) == CHILD
    assert sm._codex_id_from_pane_hook("%43", 101, sessions) is None
    monkeypatch.setattr(sm, "_codex_process_start_epoch", lambda pid: 211.0)
    assert sm._codex_id_from_pane_hook("%42", 101, sessions) is None


def test_codex_prompt_hook_records_identity_even_when_context_disabled(tmp_path):
    script = Path(__file__).resolve().parent.parent / "scripts" / "hooks" / "moss_prompt_context.sh"
    home = tmp_path / "codex"
    home.mkdir()
    env = {**os.environ, "HOME": str(tmp_path), "TMUX_PANE": "%42",
           "CC_AGENT_TYPE": "codex", "CODEX_HOME": str(home),
           "MOSS_ENABLE_PROMPT_CONTEXT_HOOK": "0"}
    result = subprocess.run(["bash", str(script)], input=json.dumps({"session_id": CHILD}),
                            capture_output=True, text=True, env=env, timeout=5)
    assert result.returncode == 0, result.stderr
    marker = tmp_path / ".moss" / "session_hooks" / "codex_panes" / "42.json"
    record = json.loads(marker.read_text())
    assert record["pane_id"] == "%42"
    assert record["session_id"] == CHILD
    assert record["codex_home"] == str(home)


def test_latest_codex_switch_tracks_child_parent_child_in_same_process(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    db = home / "logs_2.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, ts INTEGER, ts_nanos INTEGER, "
                     "thread_id TEXT, process_uuid TEXT, feedback_log_body TEXT)")
        for index, (sid, method) in enumerate(((CHILD, "thread/fork"),
                                                (PARENT, "thread/resume"),
                                                (CHILD, "thread/resume")), 1):
            conn.execute("INSERT INTO logs VALUES (?, ?, ?, ?, ?, ?)",
                         (index, 100 + index, 10, sid, "pid:123:one",
                          f'app_server.request rpc.method="{method}"'))
    monkeypatch.setattr(sm, "_codex_home_of_pane", lambda pid: str(home))
    monkeypatch.setattr(sm, "_codex_process_pid", lambda pid: 123)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 99.0)
    assert sm._codex_latest_thread_switch(42, {PARENT, CHILD}) == (CHILD, 103.00000001)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM logs WHERE id = 3")
    assert sm._codex_latest_thread_switch(42, {PARENT, CHILD}) == (PARENT, 102.00000001)
    assert sm._codex_latest_thread_switch(42, {PARENT}) == (PARENT, 102.00000001)


def test_duplicate_fork_title_uses_only_unique_visible_reply(monkeypatch):
    parent_reply = "Parent session completed the original branch review with distinct findings."
    child_reply = "Child session completed the runtime validation with distinct findings."
    replies = {"parent.jsonl": parent_reply, "child.jsonl": child_reply}
    monkeypatch.setattr(sm, "_codex_footer_title", lambda target: "Shared fork title")
    monkeypatch.setattr(sm, "_codex_home_of_pane", lambda pid: "/codex")
    monkeypatch.setattr(sm, "_codex_thread_names", lambda home: {"Shared fork title": [PARENT, CHILD]})
    monkeypatch.setattr(sm, "parse_codex_history", lambda path, limit: [
        {"role": "assistant", "parts": [{"type": "text", "text": replies[Path(path).name]}]}
    ])
    screen = [child_reply]
    monkeypatch.setattr(sm.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout="\n".join(screen)))
    sessions = [{"sessionId": PARENT, "jsonlPath": "/codex/parent.jsonl"},
                {"sessionId": CHILD, "jsonlPath": "/codex/child.jsonl"}]
    assert sm._codex_id_from_visible_history("%42", 101, sessions) == CHILD
    screen[:] = [parent_reply]
    assert sm._codex_id_from_visible_history("%42", 101, sessions) == PARENT
    screen[:] = [parent_reply, child_reply]
    assert sm._codex_id_from_visible_history("%42", 101, sessions) is None
    replies["child.jsonl"] = parent_reply
    screen[:] = [parent_reply]
    assert sm._codex_id_from_visible_history("%42", 101, sessions) is None


def test_codex_footer_title_spans_multiple_rows(monkeypatch):
    title = "现在接入了appsim，准备基于它构造query了。之前我已经弄了几个方法去构造各种benchmark的query，现…"
    screen = ("  GPT-6-Astra high fast · /work/ernie_agent · 现在接入\n"
              "  了appsim，准备基于它构造query了。之前我已经弄了几个方法去构造各种benchmark的\n"
              "  query，现…\n"
              "  ← for agents · ? for shortcuts\n")
    monkeypatch.setattr(sm.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=screen))
    monkeypatch.setattr(sm, "_codex_home_of_pane", lambda pid: "/codex")
    monkeypatch.setattr(sm, "_codex_thread_names", lambda home: {title: [CHILD]})
    assert sm._codex_footer_title("%42") == title
    assert sm._codex_id_from_footer("%42", 101) == CHILD
