"""Regression tests for Hermes /compress chat feedback and cross-harness background activity."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import time
from pathlib import Path

from moss.agent_bridge import hermes as hermes_mod
from moss.api import activity as activity_mod
from moss.api import ws as ws_mod


def _make_hermes_db(db_path: Path) -> None:
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            source TEXT,
            model TEXT,
            title TEXT,
            cwd TEXT,
            started_at REAL,
            ended_at REAL,
            last_activity_at REAL,
            message_count INTEGER,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cache_read_tokens INTEGER,
            cache_write_tokens INTEGER,
            reasoning_tokens INTEGER,
            hidden INTEGER DEFAULT 0,
            archived INTEGER DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            role TEXT,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL,
            reasoning TEXT,
            reasoning_content TEXT,
            message_uid TEXT,
            active INTEGER DEFAULT 1,
            compacted INTEGER DEFAULT 0,
            _compressed_summary INTEGER DEFAULT 0
        );
        CREATE TABLE session_turn_leases (
            conversation_id TEXT PRIMARY KEY,
            holder TEXT,
            acquired_at REAL,
            expires_at REAL
        );
        CREATE TABLE compression_locks (
            session_id TEXT PRIMARY KEY,
            holder TEXT,
            acquired_at REAL,
            expires_at REAL
        );
        CREATE TABLE async_delegations (
            delegation_id TEXT PRIMARY KEY,
            origin_session TEXT,
            origin_session_id TEXT,
            parent_session_id TEXT,
            state TEXT,
            completed_at REAL
        );
        CREATE TABLE worker_executions (
            execution_id TEXT PRIMARY KEY,
            session_id TEXT,
            status TEXT
        );
        """
    )
    now = time.time()
    con.execute(
        "INSERT INTO sessions (id, source, model, title, cwd, started_at, last_activity_at, message_count) "
        "VALUES (?, 'cli', 'gemini-4-neon', 'Compress Test', '/work/demo', ?, ?, 5)",
        ("local-comp", now - 200, now - 10),
    )
    # Earlier compacted turns (active=0, compacted=1) should STAY visible in chat scrollback
    con.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, message_uid, active, compacted, _compressed_summary) "
        "VALUES ('local-comp', 'user', 'First prompt before compress', ?, 'u1', 0, 1, 0)",
        (now - 180,),
    )
    con.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, message_uid, active, compacted, _compressed_summary) "
        "VALUES ('local-comp', 'assistant', 'First reply before compress', ?, 'a1', 0, 1, 0)",
        (now - 170,),
    )
    # Rewound/deleted turn (active=0, compacted=0) must remain hidden
    con.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, message_uid, active, compacted, _compressed_summary) "
        "VALUES ('local-comp', 'user', 'Rewound deleted turn', ?, 'u-rewound', 0, 0, 0)",
        (now - 160,),
    )
    # Compaction summary row written by Hermes /compress (role='user', _compressed_summary=1, active=1)
    con.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, message_uid, active, compacted, _compressed_summary) "
        "VALUES ('local-comp', 'user', '[CONTEXT COMPACTION — REFERENCE ONLY] Summary of prior work', ?, 'sum1', 1, 0, 1)",
        (now - 20,),
    )
    con.commit()
    con.close()


def test_hermes_compress_keeps_compacted_history_and_shows_summary(tmp_path):
    db = tmp_path / "state.db"
    _make_hermes_db(db)
    hermes_mod._HISTORY_CACHE.clear()

    msgs = hermes_mod._record_messages(str(db), "local-comp")
    contents = [m["content"] for m in msgs]
    assert "First prompt before compress" in contents
    assert "First reply before compress" in contents
    assert "Rewound deleted turn" not in contents

    summary_msgs = [m for m in msgs if m.get("isCompactionSummary")]
    assert len(summary_msgs) == 1
    sm = summary_msgs[0]
    assert sm["role"] == "assistant"
    assert "压缩" in sm["content"]
    thinking_parts = [p for p in sm.get("parts", []) if p.get("type") == "thinking"]
    assert len(thinking_parts) == 1
    assert "Summary of prior work" in thinking_parts[0]["text"]

    # Sidebar last-user preview must NOT be polluted by the compaction summary row
    sessions, _busy = hermes_mod._read_db_sessions(db)
    assert "[CONTEXT COMPACTION" not in str(sessions["local-comp"].get("_lastUserMessage") or "")


def test_hermes_compression_lock_and_async_delegations_mark_session_busy(tmp_path):
    db = tmp_path / "state.db"
    _make_hermes_db(db)
    now = time.time()
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO compression_locks (session_id, holder, acquired_at, expires_at) VALUES (?, 'pid=1', ?, ?)",
        ("local-comp", now - 2, now + 60),
    )
    con.execute(
        "INSERT INTO async_delegations (delegation_id, origin_session, origin_session_id, parent_session_id, state, completed_at) "
        "VALUES ('d1', 'local-comp', 'local-comp', 'local-comp', 'running', NULL)"
    )
    con.execute(
        "INSERT INTO async_delegations (delegation_id, origin_session, origin_session_id, parent_session_id, state, completed_at) "
        "VALUES ('d2', 'local-comp', 'local-comp', 'local-comp', 'completed', ?)",
        (now - 5,),
    )
    con.execute(
        "INSERT INTO worker_executions (execution_id, session_id, status) VALUES ('w1', 'local-comp', 'running')"
    )
    con.commit()
    con.close()

    assert hermes_mod.is_session_turn_active(str(db), "local-comp") is True
    bg = hermes_mod.hermes_background_activity(str(db), "local-comp")
    assert bg["compressing"] is True
    assert bg["subagents"] == 1
    assert bg["background"] == 1
    assert "Compressing context..." in bg["detail"]
    assert "1 subagent(s) running" in bg["detail"]
    assert "1 background task(s) running" in bg["detail"]

    _sessions, busy_sids = hermes_mod._read_db_sessions(db)
    assert "local-comp" in busy_sids


def test_stale_pane_guard_respects_background_tasks_unresolved_tools_and_busy_spinner(monkeypatch):
    now = time.time()
    old_session = {"lastActivity": now - 300, "agentState": "idle"}

    # 1. Background task/subagent active -> NEVER mark stale/idle
    assert activity_mod._is_stale_non_running_pane(
        old_session, "s1", "claude", now, check_target="%1", bg_active=True
    ) is False

    # 2. Pane visibly shows busy spinner -> NEVER mark stale/idle
    monkeypatch.setattr(activity_mod, "is_tmux_pane_explicitly_busy", lambda _t: True)
    assert activity_mod._is_stale_non_running_pane(
        old_session, "s1", "claude", now, check_target="%1", bg_active=False
    ) is False

    # 3. Unresolved tool_use at tail of transcript -> running=True -> NEVER mark stale/idle
    monkeypatch.setattr(activity_mod, "is_tmux_pane_explicitly_busy", lambda _t: False)
    monkeypatch.setattr(
        activity_mod,
        "get_agent_history",
        lambda _sid, _lim, _off, _h: {
            "success": True,
            "messages": [
                {"role": "user", "content": "Run the long build"},
                {
                    "role": "assistant",
                    "content": "",
                    "parts": [{"type": "tool_use", "id": "call_99", "name": "Bash", "inputSummary": "make -j"}],
                },
            ],
        },
    )
    tstate = activity_mod._transcript_turn_state("s1", "claude")
    assert tstate and tstate["running"] is True
    assert activity_mod._is_stale_non_running_pane(
        old_session, "s1", "claude", now, check_target="%1", bg_active=False
    ) is False


def test_codex_ws_activity_stays_busy_when_background_task_running(monkeypatch, tmp_path):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(
        "moss.session_status.codex_turn",
        lambda _p: {"running": False, "startedAt": "2026-12-10T10:00:00Z", "completedAt": "2026-12-10T10:01:00Z", "reply": "Started server"},
    )
    monkeypatch.setattr(
        "moss.background_tasks.list_codex_background",
        lambda _p, alive=True, pid=0: [
            {"taskId": "42", "status": "running", "command": "python server.py", "startedAt": "2026-12-10T10:00:30Z"}
        ],
    )
    monkeypatch.setattr("moss.session_manager.check_tmux_idle", lambda _sid, _t: True)

    act, started, detail, bg_count = ws_mod._codex_activity_detail(str(rollout), "codex-1", "demo:0", pid=1234)
    assert act == "background"
    assert started == "2026-12-10T10:00:30Z"
    assert bg_count == 1
    assert "1 background task(s) running" in detail
    assert ws_mod._codex_activity(str(rollout), "codex-1", "demo:0", pid=1234) == ("background", "2026-12-10T10:00:30Z")


def test_claude_session_background_activity_counts_subagents_and_bg_tasks(monkeypatch, tmp_path):
    jsonl = tmp_path / "sess.jsonl"
    jsonl.write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(
        "moss.background_tasks.list_background_tasks",
        lambda _p, alive=True, pid=0: [
            {"taskId": "b1", "status": "running"},
            {"taskId": "b2", "status": "completed"},
        ],
    )
    monkeypatch.setattr(
        "moss.subagents.list_subagents",
        lambda _p, pid=0: [
            {"agentId": "a1", "status": "running"},
            {"agentId": "a2", "status": "running"},
            {"agentId": "a3", "status": "stopped"},
        ],
    )
    bg = activity_mod.session_background_activity(
        {"jsonlPath": str(jsonl), "alive": True, "pid": 4321}, "sess", "claude"
    )
    assert bg["background"] == 1
    assert bg["subagents"] == 2
    assert "2 subagent(s) running" in bg["detail"]
    assert "1 background task(s) running" in bg["detail"]


def test_frontend_hermes_slash_output_parser_and_status_sync():
    html = Path("moss/static/index.html").read_text(encoding="utf-8")
    assert "extractHermesSlashOutput" in html
    assert "captureHermesSlashOutput" in html
    assert "sessionKind(selectedSession.value) === 'hermes' ? '/compress' : '/compact'" in html
    assert "clearStatusIfIdle()" in html
    assert "syncBackgroundStatus()" in html

    # Syntax-check every inline <script> block in index.html
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", html)
    assert scripts
    for idx, src in enumerate(scripts):
        proc = subprocess.run(["node", "--check"], input=src, text=True, capture_output=True)
        assert proc.returncode == 0, f"script block {idx} syntax error: {proc.stderr}"

    # Extract extractHermesSlashOutput and exercise it directly in Node.js
    m = re.search(r"function extractHermesSlashOutput\([\s\S]*?\n    \}", html)
    assert m, "extractHermesSlashOutput function not found"
    js_test = m.group(0) + r"""
const tooShort = [
  'Welcome to Hermes Agent!',
  '⚙️   /compress',
  '(._.) Not enough conversation to compress (need at least 4 messages).',
  '────────────────────────────────────────────────────────────',
  '❯ Explain this error',
  '────────────────────────────────────────────────────────────',
  ' ☤ gemini-4-neon · ctx -- · / commands · @ files · ! shell',
].join('\n');
const r1 = extractHermesSlashOutput(tooShort, '/compress');
if (!r1.done || !r1.output.includes('Not enough conversation to compress')) {
  throw new Error('r1 failed: ' + JSON.stringify(r1));
}

const inProgress = [
  '⚙️   /compress',
  'Compressing 24 messages...',
  '────────────────────────────────────────────────────────────',
  '── ⠋ compressing... · 2s ──',
  ' enter interrupt · tab queue · ctrl+c stop',
].join('\n');
const r2 = extractHermesSlashOutput(inProgress, '/compress');
if (r2.done) {
  throw new Error('r2 should not be done while compressing: ' + JSON.stringify(r2));
}

const completed = [
  '⚙️   /compress',
  '  ✅ Compressed 24 → 6 messages',
  '     124.2k → 18.4k tokens (-85%)',
  '────────────────────────────────────────────────────────────',
  '❯ ',
  '────────────────────────────────────────────────────────────',
  ' ☤ gemini-4-neon · ctx 9% · / commands · @ files · ! shell',
].join('\n');
const r3 = extractHermesSlashOutput(completed, '/compress');
if (!r3.done || !r3.output.includes('Compressed 24 → 6 messages')) {
  throw new Error('r3 failed: ' + JSON.stringify(r3));
}
console.log('NODE_SLASH_PARSER_OK');
"""
    proc = subprocess.run(["node", "-e", js_test], text=True, capture_output=True)
    assert proc.returncode == 0 and "NODE_SLASH_PARSER_OK" in proc.stdout, proc.stderr


def test_agy_background_tasks_daemon_exclusion_and_log_tail(tmp_path):
    from moss.background_tasks import (
        agy_subagent_history,
        list_agy_background,
        list_agy_subagents,
        read_agy_output,
    )

    parent_sid = "12dc4fb0-1fb4-4020-b2cd-e5a6adfd2395"
    sub_done = "92c92697-e5d2-49aa-96b9-1b8e3514307a"
    sub_live = "797e1a05-6379-4928-9f5f-d62818a43fa3"

    agy_root = tmp_path / ".gemini" / "antigravity-cli"
    presence = agy_root / "presence"
    presence.mkdir(parents=True)
    (presence / f"{sub_live}.lock").write_text("1", encoding="utf-8")

    sys_gen = agy_root / "brain" / parent_sid / ".system_generated"
    logs_dir = sys_gen / "logs"
    tasks_dir = sys_gen / "tasks"
    logs_dir.mkdir(parents=True)
    tasks_dir.mkdir(parents=True)

    sub_live_log = agy_root / "brain" / sub_live / ".system_generated" / "logs" / "transcript.jsonl"
    sub_live_log.parent.mkdir(parents=True)
    sub_live_log.write_text(
        json.dumps({"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "<USER_REQUEST>Check codebase</USER_REQUEST>", "created_at": "2026-12-10T12:00:01Z"}) + "\n"
        + json.dumps({"step_index": 2, "type": "AGENT_RESPONSE", "content": "Working on subagent check", "created_at": "2026-12-10T12:00:05Z"}) + "\n",
        encoding="utf-8",
    )

    (tasks_dir / "task-12.log").write_text("epoch 1\nepoch 2\nGUI eval step 5/11\n", encoding="utf-8")
    (tasks_dir / "task-10.log").write_text("VITE v5.4 ready on 8133\n", encoding="utf-8")

    transcript = logs_dir / "transcript.jsonl"
    rows = [
        # Daemon task (npx vite): IsDaemon="true" -> must appear in bg list, but NOT block idle forever
        {
            "step_index": 9,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T10:00:00Z",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("npx vite --host 0.0.0.0 --port 8133"),
                        "IsDaemon": json.dumps(True),
                        "toolSummary": json.dumps("Start Vite dev server"),
                    },
                }
            ],
        },
        {
            "step_index": 10,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-10T10:00:03Z",
            "content": (
                f"Created At: 2026-12-10T10:00:03Z\n"
                f"Tool is running as a background task with task id: {parent_sid}/task-10\n"
                f"Task Description: npx vite --host 0.0.0.0 --port 8133\n"
                f"Task logs are available at: file://{tasks_dir / 'task-10.log'}\nLog output:\n"
            ),
        },
        # Non-daemon awaited batch task: IsDaemon=false -> MUST count as active background task
        {
            "step_index": 11,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T11:00:00Z",
            "tool_calls": [
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("ernie-agent eval custom --suite v3"),
                        "toolSummary": json.dumps("Run GUI eval batch"),
                    },
                }
            ],
        },
        {
            "step_index": 12,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-10T11:00:05Z",
            "content": (
                f"Created At: 2026-12-10T11:00:05Z\n"
                f"Tool is running as a background task with task id: {parent_sid}/task-12\n"
                f"Task Description: ernie-agent eval custom --suite v3\n"
                f"Task logs are available at: file://{tasks_dir / 'task-12.log'}\nLog output:\n"
            ),
        },
        # Completed task + canceled task
        {
            "step_index": 13,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T11:10:00Z",
            "tool_calls": [
                {"name": "run_command", "args": {"CommandLine": json.dumps("pytest -q"), "toolSummary": json.dumps("Run pytest")}},
                {"name": "run_command", "args": {"CommandLine": json.dumps("sleep 999"), "toolSummary": json.dumps("Long sleep")}},
            ],
        },
        {
            "step_index": 14,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-10T11:10:02Z",
            "content": f"Tool is running as a background task with task id: {parent_sid}/task-14\nTask Description: pytest -q\nLog output:\n",
        },
        {
            "step_index": 15,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-10T11:10:02Z",
            "content": f"Tool is running as a background task with task id: {parent_sid}/task-15\nTask Description: sleep 999\nLog output:\n",
        },
        {
            "step_index": 16,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-10T11:10:15Z",
            "content": f'<SYSTEM_MESSAGE>\nTask id "{parent_sid}/task-14" finished with result:\nCommand exited with code 0.\n</SYSTEM_MESSAGE>',
        },
        {
            "step_index": 17,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-10T11:10:20Z",
            "content": f'<SYSTEM_MESSAGE>\nTask id "{parent_sid}/task-15" was canceled with result:\nTool execution was canceled\n</SYSTEM_MESSAGE>',
        },
        # Two subagents: sub_done completed, sub_live still running
        {
            "step_index": 20,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T12:00:00Z",
            "tool_calls": [
                {"name": "invoke_subagent", "args": {"TypeName": json.dumps("research"), "Role": json.dumps("Done Researcher")}},
                {"name": "invoke_subagent", "args": {"TypeName": json.dumps("research"), "Role": json.dumps("Live Researcher")}},
            ],
        },
        {
            "step_index": 21,
            "type": "GENERIC",
            "created_at": "2026-12-10T12:00:01Z",
            "content": "Created the following subagent:\n" + json.dumps({"conversationId": sub_done}),
        },
        {
            "step_index": 22,
            "type": "GENERIC",
            "created_at": "2026-12-10T12:00:02Z",
            "content": "Created the following subagent:\n" + json.dumps({"conversationId": sub_live, "logAbsoluteUri": f"file://{sub_live_log}"}),
        },
        {
            "step_index": 23,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-10T12:01:00Z",
            "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-10T12:01:00Z sender={sub_done} priority=MESSAGE_PRIORITY_HIGH content=Done!\n</SYSTEM_MESSAGE>",
        },
    ]
    transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    bg_list = list_agy_background(str(transcript), alive=True, pid=0)
    by_id = {r["taskId"]: r for r in bg_list}
    assert by_id["task-10"]["status"] == "running"
    assert by_id["task-10"]["isDaemon"] is True
    assert by_id["task-12"]["status"] == "running"
    assert by_id["task-12"]["isDaemon"] is False
    assert by_id["task-14"]["status"] == "completed"
    assert by_id["task-14"]["exitCode"] == 0
    assert by_id["task-15"]["status"] == "killed"

    out = read_agy_output(str(transcript), "task-12", tail=64)
    assert out and not out["missing"] and "GUI eval step 5/11" in out["text"]

    subs = list_agy_subagents(str(transcript), alive=True)
    sub_by_id = {s["agentId"]: s for s in subs}
    assert sub_by_id[sub_done]["status"] == "completed"
    assert sub_by_id[sub_live]["status"] == "running"
    assert sub_by_id[sub_live]["toolUseId"] == f"agy:{parent_sid}:step:20:tool:1"

    shist = agy_subagent_history(str(transcript), sub_live)
    assert shist and shist["total"] == 2

    # session_background_activity counts ONLY non-daemon running tasks + running subagents
    bg_act = activity_mod.session_background_activity(
        {"jsonlPath": str(transcript), "alive": True, "pid": 0}, parent_sid, "agy"
    )
    assert bg_act["background"] == 1
    assert bg_act["subagents"] == 1
    assert "1 subagent(s) running" in bg_act["detail"]
    assert "1 background task(s) running" in bg_act["detail"]

    # Once task-12 and sub_live finish, daemon task-10 alone does NOT keep background/subagents > 0
    (presence / f"{sub_live}.lock").unlink()
    with transcript.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "step_index": 24,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-10T12:05:00Z",
            "content": f'<SYSTEM_MESSAGE>\nTask id "{parent_sid}/task-12" finished with result:\nCommand exited with code 0.\n</SYSTEM_MESSAGE>',
        }) + "\n")
        f.write(json.dumps({
            "step_index": 25,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-10T12:05:02Z",
            "content": f"<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-10T12:05:02Z sender={sub_live} content=Finished!\n</SYSTEM_MESSAGE>",
        }) + "\n")

    bg_act_after = activity_mod.session_background_activity(
        {"jsonlPath": str(transcript), "alive": True, "pid": 0}, parent_sid, "agy"
    )
    assert bg_act_after["background"] == 0
    assert bg_act_after["subagents"] == 0
    assert bg_act_after["detail"] == ""


def test_hermes_modern_busy_prompt_and_approval_modal_waiting(monkeypatch):
    from moss import session_manager as sm

    # 1. Modern Hermes prompt_toolkit CLI busy screen (`☤ ❯ msg=interrupt · /queue ...`)
    busy_cli = "\n".join([
        "Working through tests...",
        "────────────────────────────────────────────────────────────",
        "☤ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "────────────────────────────────────────────────────────────",
        " ☤ gemini-4-neon · ~334K/1M · [███░░░░░░░] ~32%   / commands · @ files · ! shel",
    ])
    monkeypatch.setattr(
        sm.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout=busy_cli, stderr=""),
    )
    assert sm.check_tmux_idle("local-1", "%252") is False
    assert sm.is_tmux_pane_explicitly_busy("%252") is True

    # 2. Modern Hermes Ink ui-tui busy StatusRule (unicode spinner without verb, and kaomoji + verb…)
    for status_line in (
        "─ ⠋  · 12s │ gemini-4-neon │ ~32%",
        "─ (ﾉ◕ヮ◕)ﾉ pondering…   · 12s │ gemini-4-neon │ ~32%",
    ):
        ui_tui_busy = "\n".join([
            "❯ Type / to browse commands, or Ctrl+P for the palette",
            status_line,
        ])
        monkeypatch.setattr(
            sm.subprocess,
            "run",
            lambda *a, _out=ui_tui_busy, **kw: subprocess.CompletedProcess(a[0], 0, stdout=_out, stderr=""),
        )
        assert sm.check_tmux_idle("local-1", "%252") is False

    # 3. Hermes prompt_toolkit approval modal WITH `⚠ ❯ ` prompt line rendered BELOW the panel!
    approval_cli = "\n".join([
        "╭──────────────────────────────────────────────╮",
        "│ ⚠️  Dangerous Command                         │",
        "│                                              │",
        "│ kill 3177179                                 │",
        "│                                              │",
        "│ ❯ 1. Allow once                              │",
        "│   2. Allow for this session                  │",
        "│   3. Add to permanent allowlist              │",
        "│   4. Deny                                    │",
        "╰──────────────────────────────────────────────╯",
        "  ↑/↓ to select, Enter to confirm  (294s)",
        "⚠ ❯ ",
        " ☤ gemini-4-neon · ~32%   / commands · @ files · ! shell",
    ])
    monkeypatch.setattr(
        sm.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout=approval_cli, stderr=""),
    )
    sm._refresh_tmux_waiting("%252")
    waiting = sm.cached_tmux_waiting("%252")
    assert waiting is not None and waiting.get("waiting") is True
    assert waiting.get("kind") == "permission"
    assert len(waiting.get("choices") or []) >= 4
    assert sm.check_tmux_idle("local-1", "%252") is False

    # 4. Stale approval scrolled ABOVE a bare idle `❯ ` composer line MUST still be ignored
    stale_above_idle = "\n".join([
        "⚠️  Dangerous Command",
        "  1. Allow once",
        "  2. Deny",
        "✓ Allowed once.",
        "────────────────────────────────────────────────────────────",
        "❯ ",
        "────────────────────────────────────────────────────────────",
        " ☤ gemini-4-neon · ~32%   / commands · @ files · ! shell",
    ])
    monkeypatch.setattr(
        sm.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout=stale_above_idle, stderr=""),
    )
    sm._refresh_tmux_waiting("%252")
    assert sm.cached_tmux_waiting("%252") is None
    assert sm.check_tmux_idle("local-1", "%252") is True


def test_hermes_owner_fallback_max_msg_timestamp_and_fast_completion(monkeypatch, tmp_path):
    import asyncio

    db = tmp_path / "state.db"
    _make_hermes_db(db)
    now = time.time()
    con = sqlite3.connect(db)
    # Insert a final assistant reply 50s newer than sessions.last_activity_at
    con.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, message_uid, active, compacted, _compressed_summary) "
        "VALUES ('local-comp', 'user', 'Quick math: 2+2?', ?, 'u-fast', 1, 0, 0)",
        (now + 40,),
    )
    con.execute(
        "INSERT INTO messages (session_id, role, content, timestamp, message_uid, active, compacted, _compressed_summary) "
        "VALUES ('local-comp', 'assistant', 'The answer is 4.', ?, 'a-fast', 1, 0, 0)",
        (now + 50,),
    )
    con.commit()
    con.close()

    sessions, _busy = hermes_mod._read_db_sessions(db)
    assert sessions["local-comp"]["last_activity_at"] >= now + 50

    # Ownership fallback from tmux owner when CC_OWNER_USER_ID env is absent
    monkeypatch.setattr("moss.ownership.get_session_owner", lambda _sid: None)
    monkeypatch.setattr(
        "moss.ownership.get_tmux_owner",
        lambda name: {"user_id": "user:alice", "username": "alice"} if name == "monitor" else None,
    )
    built = hermes_mod._build_session(
        "local-comp",
        sessions["local-comp"],
        db,
        tmp_path,
        pane={"name": "monitor", "index": "8", "windowId": "@8", "paneId": "%252", "pid": 99999, "cwd": "/work/demo"},
        env={},
        busy=False,
    )
    assert built.owner_user_id == "user:alice"
    assert built.owner_username == "alice"

    # Verify fast idle->idle turn completion detection in activity.py:
    # Seed baseline fingerprint for turn 1, then advance messageCount/lastActivity + reply for turn 2
    act_key = "hermes:local-fast-test"
    activity_mod.global_activity[act_key] = "idle"
    replies = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "reply one", "uuid": "m1"}]
    monkeypatch.setattr(
        activity_mod,
        "get_agent_history",
        lambda _sid, _lim, _off, _h: {"success": True, "messages": list(replies)},
    )
    t1 = activity_mod._transcript_turn_state("local-fast-test", "hermes")
    assert t1 and t1["fp"]
    activity_mod._record_announced_turn_fp(act_key, t1)
    activity_mod._record_observed_stamp(act_key, ("2026-12-10T12:00:00Z", 2))
    assert activity_mod._should_announce_transcript_completion(act_key, t1) is False

    # Now a <3s turn finishes between monitor ticks: lastActivity & messageCount advance, new reply m2 exists
    replies.extend([{"role": "user", "content": "q2"}, {"role": "assistant", "content": "reply two", "uuid": "m2"}])
    t2 = activity_mod._transcript_turn_state("local-fast-test", "hermes")
    assert t2 and not t2["running"]
    assert activity_mod._should_announce_transcript_completion(act_key, t2) is True
    activity_mod._record_announced_turn_fp(act_key, t2)
    assert activity_mod._should_announce_transcript_completion(act_key, t2) is False
    assert asyncio.iscoroutinefunction(activity_mod._global_activity_monitor)


def test_global_activity_monitor_agy_bg_blocks_completion_and_hermes_fast_turn_fires(monkeypatch, tmp_path):
    import asyncio

    agy_sid = "12dc4fb0-1fb4-4020-b2cd-e5a6adfd2395"
    hermes_sid = "local-hermes-fast-e2e"
    agy_key = f"agy:{agy_sid}"
    hermes_key = f"hermes:{hermes_sid}"

    # Prepare AGY transcript with 1 running non-daemon background task
    sys_gen = tmp_path / "brain" / agy_sid / ".system_generated"
    (sys_gen / "logs").mkdir(parents=True)
    agy_jsonl = sys_gen / "logs" / "transcript.jsonl"
    agy_jsonl.write_text(
        json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T13:00:00Z",
            "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps("python eval.py"), "toolSummary": json.dumps("Run eval")}}],
        }) + "\n"
        + json.dumps({
            "step_index": 2,
            "type": "GENERIC",
            "status": "RUNNING",
            "created_at": "2026-12-10T13:00:02Z",
            "content": f"Tool is running as a background task with task id: {agy_sid}/task-2\nTask Description: python eval.py\nLog output:\n",
        }) + "\n",
        encoding="utf-8",
    )

    published_events: list[dict] = []

    async def fake_publish(ev, *, record=True):
        item = {**ev, "id": f"ev-{len(published_events)+1}", "timestamp": time.time()}
        published_events.append(item)
        return item

    sessions_state = [
        {
            "sessionId": agy_sid,
            "localSessionId": agy_sid,
            "globalSessionId": f"local:agy:{agy_sid}",
            "harness": "agy",
            "alive": True,
            "pid": 0,
            "inTmux": "society_2:2",
            "tmuxPaneId": "%239",
            "agentState": "idle",
            "jsonlPath": str(agy_jsonl),
            "cwdShort": "society",
            "ownerUserId": "user:alice",
            "ownerUsername": "alice",
            "lastActivity": "2026-12-10T13:00:05Z",
            "messageCount": 4,
        },
        {
            "sessionId": hermes_sid,
            "localSessionId": hermes_sid,
            "globalSessionId": f"local:hermes:{hermes_sid}",
            "harness": "hermes",
            "alive": True,
            "pid": 0,
            "inTmux": "monitor:8",
            "tmuxPaneId": "%252",
            "agentState": "idle",
            "hermesDbPath": "",
            "cwdShort": "moss",
            "ownerUserId": None,
            "ownerUsername": None,
            "lastActivity": "2026-12-10T13:00:00Z",
            "messageCount": 2,
        },
    ]

    hermes_messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "initial answer", "uuid": "h1"},
    ]

    monkeypatch.setattr(activity_mod, "discover_agent_sessions_cached", lambda: [dict(s) for s in sessions_state])
    monkeypatch.setattr(activity_mod, "_pane_targets", lambda: {"society_2:2": "society_2:2.0", "monitor:8": "monitor:8.0"})
    monkeypatch.setattr(activity_mod, "check_tmux_waiting", lambda _sid, _t: None)
    # Even though TUI pane looks idle (`>` visible), AGY has task-2 running in background!
    monkeypatch.setattr(activity_mod, "check_tmux_idle", lambda _sid, _t: True)
    monkeypatch.setattr(activity_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(
        "moss.ownership.get_session_owner",
        lambda sid: {"user_id": "user:alice", "username": "alice"} if sid == hermes_sid else None,
    )
    monkeypatch.setattr(
        activity_mod,
        "get_agent_history",
        lambda sid, _lim, _off, _h: (
            {"success": True, "messages": list(hermes_messages)}
            if sid == hermes_sid
            else {"success": True, "messages": [{"role": "user", "content": "eval"}, {"role": "assistant", "content": "started task-2", "uuid": "a1"}]}
        ),
    )

    activity_mod.global_activity[agy_key] = "busy"
    activity_mod._announced_turn_fp.pop(agy_key, None)
    activity_mod._observed_turn_stamp.pop(agy_key, None)
    activity_mod.global_activity.pop(hermes_key, None)
    activity_mod._announced_turn_fp.pop(hermes_key, None)
    activity_mod._observed_turn_stamp.pop(hermes_key, None)

    async def run_ticks(n: int):
        count = 0

        async def fake_sleep(_sec):
            nonlocal count
            count += 1
            if count > n:
                raise asyncio.CancelledError()

        monkeypatch.setattr(activity_mod.asyncio, "sleep", fake_sleep)
        try:
            await activity_mod._global_activity_monitor()
        except asyncio.CancelledError:
            pass

    # Tick 1:
    # - AGY had prev="busy", pane looks idle, task-2 is running in background ->
    #   transitions to "background" (not foreground "busy"), sets detail/bg, and emits
    #   session.completed once for the settled foreground turn ("started task-2").
    # - Hermes has prev=None, idle -> seeds baseline turn fp without firing session.completed.
    asyncio.run(run_ticks(1))
    assert activity_mod.global_activity[agy_key] == "background"
    assert activity_mod.global_activity_detail.get(agy_key) == "1 background task(s) running"
    assert activity_mod.global_activity_bg.get(agy_key) == {"background": 1, "subagents": 0}
    assert [e["harness"] for e in published_events if e["type"] == "session.completed"] == ["agy"]
    assert "started task-2" in published_events[0]["summary"]

    # Between Tick 1 and Tick 2 (<3s): Hermes completes a fast turn (messageCount 2->4, new reply h2),
    # while AGY's task-2 also finishes without producing a new assistant reply!
    hermes_messages.extend([
        {"role": "user", "content": "quick follow-up"},
        {"role": "assistant", "content": "fast hermes reply", "uuid": "h2"},
    ])
    sessions_state[1]["lastActivity"] = "2026-12-10T13:00:02Z"
    sessions_state[1]["messageCount"] = 4
    with agy_jsonl.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "step_index": 3,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-10T13:00:03Z",
            "content": f'<SYSTEM_MESSAGE>\nTask id "{agy_sid}/task-2" finished with result:\nCommand exited with code 0.\n</SYSTEM_MESSAGE>',
        }) + "\n")

    # Tick 2 + Tick 3: AGY settles from background -> idle without duplicating its
    # already-announced foreground reply, while Hermes emits session.completed ONCE on Tick 2.
    asyncio.run(run_ticks(2))
    completed_by_harness = [e["harness"] for e in published_events if e["type"] == "session.completed"]
    assert completed_by_harness == ["agy", "hermes"]
    hermes_ev = next(e for e in published_events if e["harness"] == "hermes")
    assert hermes_ev["ownerUserId"] == "user:alice"
    assert hermes_ev["ownerUsername"] == "alice"
    assert "fast hermes reply" in hermes_ev["summary"]
    assert activity_mod.global_activity[agy_key] == "idle"
    assert agy_key not in activity_mod.global_activity_detail


