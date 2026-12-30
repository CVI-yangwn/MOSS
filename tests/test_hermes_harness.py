"""Unit and integration tests for HermesHarness and DSH removal."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from moss.agent_bridge import hermes as hermes_mod
from moss.agent_bridge.base import AgentSessionCreate
from moss.agent_bridge.registry import default_registry


def _make_hermes_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    con.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            model TEXT,
            title TEXT,
            cwd TEXT,
            started_at REAL NOT NULL,
            ended_at REAL,
            last_activity_at REAL,
            message_count INTEGER DEFAULT 0,
            input_tokens INTEGER DEFAULT 0,
            output_tokens INTEGER DEFAULT 0,
            cache_read_tokens INTEGER DEFAULT 0,
            cache_write_tokens INTEGER DEFAULT 0,
            reasoning_tokens INTEGER DEFAULT 0,
            hidden INTEGER DEFAULT 0,
            archived INTEGER DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL NOT NULL,
            reasoning TEXT,
            reasoning_content TEXT,
            message_uid TEXT,
            active INTEGER DEFAULT 1,
            _compressed_summary INTEGER DEFAULT 0
        );
        CREATE TABLE session_turn_leases (
            conversation_id TEXT PRIMARY KEY,
            holder_id TEXT NOT NULL,
            acquired_at REAL NOT NULL,
            expires_at REAL NOT NULL
        );
        """
    )
    now = time.time()
    con.execute(
        """
        INSERT INTO sessions (id, source, model, title, cwd, started_at, last_activity_at,
                              message_count, input_tokens, output_tokens, cache_read_tokens, hidden)
        VALUES (?, 'cli', 'gemini-4-neon', 'Build feature', '/work/repo', ?, ?, 3, 1200, 340, 800, 0)
        """,
        ("local-aaa", now - 60, now - 5),
    )
    con.execute(
        """
        INSERT INTO sessions (id, source, model, title, cwd, started_at, ended_at, last_activity_at,
                              message_count, hidden)
        VALUES (?, 'cli', 'gemini-4-neon', 'Hidden helper', '/work/repo', ?, ?, ?, 1, 1)
        """,
        ("local-hidden", now - 120, now - 110, now - 110),
    )
    con.execute(
        """
        INSERT INTO sessions (id, source, model, title, cwd, started_at, ended_at, last_activity_at,
                              message_count, hidden)
        VALUES (?, 'telegram', 'gemini-4-neon', 'Gateway chat', '/work/repo', ?, ?, ?, 1, 0)
        """,
        ("tg-1", now - 90, now - 80, now - 80),
    )
    con.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES (?, 'user', ?, ?, ?)",
        ("local-aaa", "Check the git status please", now - 50, "u1"),
    )
    con.execute(
        """
        INSERT INTO messages (session_id, role, content, tool_calls, reasoning, timestamp, message_uid)
        VALUES (?, 'assistant', ?, ?, ?, ?, ?)
        """,
        (
            "local-aaa",
            "Running git status now.",
            json.dumps([{"id": "tc_1", "function": {"name": "terminal", "arguments": '{"command": "git status"}'}}]),
            "Let me inspect the repository first.",
            now - 45,
            "a1",
        ),
    )
    con.execute(
        """
        INSERT INTO messages (session_id, role, content, tool_call_id, tool_name, timestamp, message_uid)
        VALUES (?, 'tool', ?, 'tc_1', 'terminal', ?, ?)
        """,
        ("local-aaa", "On branch moss", now - 44, "t1"),
    )
    con.execute(
        """
        INSERT INTO messages (session_id, role, content, timestamp, message_uid, active)
        VALUES (?, 'user', 'superseded message', ?, 'u-inactive', 0)
        """,
        ("local-aaa", now - 40),
    )
    con.commit()
    con.close()


def test_registry_registers_hermes_and_removes_dsh():
    assert "hermes" in default_registry.names()
    assert "dsh" not in default_registry.names()
    assert isinstance(default_registry.get("hermes"), hermes_mod.HermesHarness)


@pytest.mark.parametrize(
    "comm, args, expected",
    [
        ("hermes", "hermes", True),
        ("hermes", "/home/u/.local/bin/hermes chat --yolo", True),
        ("hermes", "python3 -I -c if '--print-runtime-command' in x or '--run-module' in x: pass; from hermes_cli.main import main; sys.exit(main()) chat --accept-hooks --yolo", True),
        ("hermes", "python3 -I -c from hermes_cli.main import main; sys.exit(main()) --print-runtime-command", False),
        ("python3", "/home/u/.hermes/hermes-agent/venv/bin/python -c from hermes_cli.main import main; sys.exit(main()) --resume local-1", True),
        ("node", "/home/u/.hermes/hermes-tui/dist/cli.js", True),
        ("hermes", "hermes gateway run", False),
        ("hermes", "hermes sessions list", False),
        ("hermes", "hermes --oneshot -q hi", False),
        ("python3", "python3 /tmp/hermes_kernel_runner.py", False),
        ("python3", "python3 /home/u/.hermes/hermes-agent/process_supervisor.py", False),
        ("bash", "bash -lc ls", False),
    ],
)
def test_is_hermes_process_cmdline_filters_interactive_chat_only(comm, args, expected):
    assert hermes_mod.is_hermes_process_cmdline(comm, args) is expected


def test_discover_sessions_reads_sqlite_and_binds_exact_breadcrumb(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "terminal-sessions").mkdir(parents=True)
    _make_hermes_db(home / "state.db")
    monkeypatch.setenv("HERMES_HOME", str(home))
    hermes_mod._HISTORY_CACHE.clear()

    # Live pane with matching terminal breadcrumb
    crumb = home / "terminal-sessions" / "tty-dev-pts-9"
    crumb.write_text(json.dumps({"session_id": "local-aaa", "cwd": "/work/repo", "ts": time.time()}))
    live_pane = {
        "name": "dev", "index": "2", "windowId": "@7", "paneId": "%77",
        "pid": 4321, "treePids": [4321], "tty": "/dev/pts/9", "cwd": "/work/repo",
    }
    pending_pane = {
        "name": "dev", "index": "3", "windowId": "@8", "paneId": "%88",
        "pid": 4322, "treePids": [4322], "tty": "/dev/pts/10", "cwd": "/work/other",
    }
    monkeypatch.setattr(hermes_mod, "_live_panes", lambda: [live_pane, pending_pane])
    monkeypatch.setattr(hermes_mod, "_process_env", lambda pid: {"HERMES_HOME": str(home), "CC_OWNER_USER_ID": "user:alice", "CC_OWNER_USERNAME": "alice"})
    monkeypatch.setattr(hermes_mod, "_process_start_epoch", lambda pid: time.time() - 2)
    monkeypatch.setattr(hermes_mod, "_process_cmdline", lambda pid: "hermes chat")

    sessions = {s.session_id: s for s in hermes_mod.HermesHarness().discover_sessions()}

    assert "local-aaa" in sessions
    assert "local-hidden" not in sessions
    assert "tg-1" not in sessions
    assert "tmux:hermes:%88" in sessions

    active = sessions["local-aaa"]
    assert active.alive is True
    assert active.status == "idle"
    assert active.tmux_session == "dev:2"
    assert active.raw["tmuxPaneId"] == "%77"
    assert active.raw["tmuxWindowId"] == "@7"
    assert active.raw["model"] == "gemini-4-neon"
    assert active.raw["lastUserMessage"] == "Check the git status please"
    assert active.raw["statusLine"]["contextTokens"] == 2000
    assert active.owner_user_id == "user:alice"

    pending = sessions["tmux:hermes:%88"]
    assert pending.alive is True
    assert pending.raw["pendingThread"] is True
    assert pending.raw["tmuxPaneId"] == "%88"

    # A stale breadcrumb from an earlier process on a recycled PTY must NOT hijack a newer pane
    stale_crumb = home / "terminal-sessions" / "tty-dev-pts-10"
    stale_crumb.write_text(json.dumps({"session_id": "local-aaa", "cwd": "/work/other", "ts": time.time() - 30}))
    sessions_after_stale = {s.session_id: s for s in hermes_mod.HermesHarness().discover_sessions()}
    assert "tmux:hermes:%88" in sessions_after_stale
    assert sessions_after_stale["local-aaa"].raw["tmuxPaneId"] == "%77"

    # Active turn lease flips status to running/working
    con = sqlite3.connect(str(home / "state.db"))
    con.execute(
        "INSERT INTO session_turn_leases VALUES ('local-aaa', 'cli:1', ?, ?)",
        (time.time(), time.time() + 60),
    )
    con.commit()
    con.close()

    refreshed = {s.session_id: s for s in hermes_mod.HermesHarness().discover_sessions()}
    assert refreshed["local-aaa"].status == "running"
    assert refreshed["local-aaa"].raw["agentState"] == "working"
    assert hermes_mod.is_session_turn_active(str(home / "state.db"), "local-aaa") is True


def test_history_and_cross_harness_extractor(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    db_path = home / "state.db"
    _make_hermes_db(db_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(hermes_mod, "_live_panes", lambda: [])
    hermes_mod._HISTORY_CACHE.clear()

    hist = hermes_mod.HermesHarness().get_history("local-aaa", limit=50, offset=0)
    assert hist is not None
    msgs = hist.messages
    assert [m["role"] for m in msgs] == ["user", "assistant", "tool_result"]
    assert msgs[0]["content"] == "Check the git status please"
    parts = msgs[1]["parts"]
    assert [p["type"] for p in parts] == ["thinking", "text", "tool_use"]
    assert parts[2]["name"] == "Bash"
    assert parts[2]["id"] == "tc_1"
    assert msgs[2]["toolUseId"] == "tc_1"
    assert msgs[2]["toolName"] == "Bash"
    assert msgs[2]["content"] == "On branch moss"

    from moss.services import harness_converter
    conv = harness_converter.extract_conversation("hermes", str(db_path), session_id="local-aaa")
    assert conv.source_harness == "hermes"
    assert conv.has_content is True
    assert [(m.role, m.text) for m in conv.messages] == [
        ("user", "Check the git status please"),
        ("assistant", "Running git status now."),
    ]


def test_send_interrupt_kill_and_stale_pending_rejected(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "terminal-sessions").mkdir(parents=True)
    _make_hermes_db(home / "state.db")
    monkeypatch.setenv("HERMES_HOME", str(home))
    pane = {
        "name": "work", "index": "0", "windowId": "@1", "paneId": "%55",
        "pid": 999, "treePids": [999], "tty": "/dev/pts/3", "cwd": "/work/repo",
    }
    monkeypatch.setattr(hermes_mod, "_live_panes", lambda: [pane])
    monkeypatch.setattr(hermes_mod, "_process_env", lambda pid: {"HERMES_HOME": str(home)})
    monkeypatch.setattr(hermes_mod, "_process_start_epoch", lambda pid: time.time())
    monkeypatch.setattr(hermes_mod, "_process_cmdline", lambda pid: "hermes chat")

    sent = []
    tmux_calls = []
    from moss import session_manager as sm
    monkeypatch.setattr(sm, "send_tmux_prompt", lambda target, msg: sent.append((target, msg)) or {"success": True})
    monkeypatch.setattr(hermes_mod.subprocess, "run", lambda argv, **kw: tmux_calls.append(argv) or SimpleNamespace(returncode=0, stdout="", stderr=""))

    adapter = hermes_mod.HermesHarness()
    assert adapter.send_message("tmux:hermes:%55", "first turn").success is True
    assert sent == [("%55", "first turn")]

    # Once Hermes writes its breadcrumb, the old pending ID must fail closed.
    (home / "terminal-sessions" / "tty-dev-pts-3").write_text(
        json.dumps({"session_id": "local-aaa", "cwd": "/work/repo", "ts": time.time()})
    )
    assert adapter.send_message("tmux:hermes:%55", "stale").success is False
    assert adapter.interrupt("local-aaa").success is True
    assert adapter.kill_session("local-aaa").success is True
    assert ["tmux", "send-keys", "-t", "%55", "C-c"] in tmux_calls
    assert ["tmux", "kill-pane", "-t", "%55"] in tmux_calls


def test_discover_skills_reads_hermes_home_and_workspace(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    ws = tmp_path / "workspace"
    (home / "skills" / "dev" / "my-hermes-skill").mkdir(parents=True)
    (home / "skills" / "dev" / "my-hermes-skill" / "SKILL.md").write_text(
        "---\nname: my-hermes-skill\ndescription: Global Hermes skill\n---\nBody\n"
    )
    (ws / ".agents" / "skills" / "repo-skill").mkdir(parents=True)
    (ws / ".agents" / "skills" / "repo-skill" / "SKILL.md").write_text(
        "---\nname: repo-skill\ndescription: Repo skill\n---\nBody\n"
    )
    monkeypatch.setenv("HERMES_HOME", str(home))
    session = hermes_mod._build_session("local-aaa", {"cwd": str(ws)}, home / "state.db", home)
    skills = hermes_mod.discover_skills(session)
    names = [s["name"] for s in skills]
    assert "repo-skill" in names
    assert "my-hermes-skill" in names


def test_hermes_new_window_and_input_reject_stale_session(tmp_path, monkeypatch):
    from moss.api import sessions as sessions_api
    from moss import session_manager as sm

    fake_bin = tmp_path / "hermes"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("MOSS_HERMES_BIN", str(fake_bin))

    launchers = []
    tmux_calls = []
    monkeypatch.setattr(sm, "_write_tmux_launcher", lambda name, setup, cmd: launchers.append((name, setup, cmd)) or "/tmp/hermes-win.sh")
    monkeypatch.setattr(sessions_api, "launch_env", lambda uid, h, cwd: {"MOSS_HERMES_MODEL": "gemini-4-neon"})

    def fake_run(argv, **kwargs):
        tmux_calls.append(argv)
        if argv[:2] == ["tmux", "new-window"]:
            return SimpleNamespace(returncode=0, stdout="4\t@44\t%44\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sessions_api.subprocess, "run", fake_run)

    body = json.dumps({"cwd": str(tmp_path), "command": "hermes", "windowName": "h-win"}).encode()

    async def receive():
        return {"type": "http.request", "body": body}

    req = Request({"type": "http", "headers": [(b"x-moss-username", b"alice"), (b"x-moss-user-id", b"user:alice")]}, receive)
    resp = asyncio.run(sessions_api.tmux_tree_new_window("work", req))
    payload = json.loads(resp.body)
    assert resp.status_code == 200
    assert payload["success"] is True
    assert payload["tmuxWindowId"] == "@44"
    assert payload["tmuxPaneId"] == "%44"
    assert "chat --accept-hooks --yolo --model gemini-4-neon" in launchers[0][2]

    # Stale pending hermes id must return 409 on /api/sessions/{sid}/input
    monkeypatch.setattr(hermes_mod.HermesHarness, "_live_session", lambda self, sid: None)
    inp_body = json.dumps({"text": "/help"}).encode()

    async def recv_inp():
        return {"type": "http.request", "body": inp_body}

    inp_req = Request({"type": "http", "headers": [], "query_string": b"harness=hermes"}, recv_inp)
    inp_resp = asyncio.run(sessions_api.terminal_input("tmux:hermes:%44", inp_req))
    assert inp_resp.status_code == 409


def test_hermes_terminal_proxy_uses_stable_pane_and_rejects_stale(tmp_path, monkeypatch):
    from moss import ownership
    from moss.api import terminal
    from moss.agent_bridge.base import AgentSession
    from moss.auth import CurrentUser

    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    live = AgentSession(
        "hermes", "local-live-1", "/tmp", alive=True, status="idle",
        tmux_session="hermes-test-tmux:1", owner_user_id="user:alice", owner_username="alice",
        raw={"tmuxPaneId": "%91", "tmuxWindowId": "@9"},
    )
    monkeypatch.setattr(hermes_mod.HermesHarness, "_live_session", lambda self, sid: live if sid == "local-live-1" else None)

    def req(sid: str, username: str) -> Request:
        r = Request({
            "type": "http",
            "headers": [],
            "query_string": f"mode=remote&session={sid}&harness=hermes".encode(),
        })
        monkeypatch.setattr(terminal, "current_user", lambda _r, u=username: CurrentUser(f"user:{u}", u, True))
        return r

    assert terminal._terminal_target(req("local-live-1", "alice"), write=True) == ("--tmux-pane", "%91")
    assert terminal._mobile_tmux_name(req("local-live-1", "alice"), write=True) == "%91"
    assert terminal._terminal_target(req("stale-id", "alice"), write=True) == ()
    assert terminal._terminal_target(req("local-live-1", "bob"), write=True) == ()


def test_frontend_index_wires_hermes_and_removes_dsh():
    import re
    import subprocess

    root = Path(__file__).resolve().parents[1]
    html = (root / "moss" / "static" / "index.html").read_text(encoding="utf-8")

    # No dsh remnants left in frontend
    assert re.findall(r"(?i)(?:\bdsh\b|_dshSession|h-dsh|hasDsh)", html) == []
    # Hermes assets and wiring present
    assert (root / "moss" / "static" / "assets" / "harness" / "hermes.svg").is_file()
    assert not (root / "moss" / "static" / "assets" / "harness" / "dsh.svg").exists()
    assert not (root / "scripts" / "moss_dsh_bridge.py").exists()
    assert "{ id: 'hermes', label: 'Hermes', icon: '/static/assets/harness/hermes.svg?v=3' }" in html
    assert "{ id: 'hermes', label: 'Hermes', command: 'hermes', agent: true }" in html
    assert "const hermesCommands = [" in html
    assert 'id="settings-hermes-model"' in html
    assert '<option value="hermes">#hermes</option>' in html
    assert "agentType === 'hermes'" in html

    # Execute key frontend helper snippets in Node
    script = r"""
const assert = require('assert');
const html = require('fs').readFileSync(process.argv[1], 'utf8');
assert.ok(html.includes('h-hermes'), 'missing h-hermes css');
const delRe = html.match(/const delMatch = !imgs\.length && msg\.match\((\/\^#\([^)]+\)\\s\+\(\[\\s\\S\]\+\)\$\/i)\);/);
assert.ok(delRe, 'delegation regex not found');
const re = eval(delRe[1]);
assert.ok(re.test('#hermes check tests'), '#hermes must match');
assert.ok(!re.test('#dsh check tests'), '#dsh must not match');
const keyRe = html.match(/const keyed = key\.match\((\/\^\(\[\^:\]\+\):\([^)]+\):\(\.\+\)\$\/)\);/);
assert.ok(keyRe, 'notification key regex not found');
const kre = eval(keyRe[1]);
assert.deepEqual(kre.exec('local:hermes:local-abc').slice(1), ['local', 'hermes', 'local-abc']);
assert.equal(kre.exec('local:dsh:tmux:x'), null);
"""
    proc = subprocess.run(["node", "-e", script, str(root / "moss" / "static" / "index.html")], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr

