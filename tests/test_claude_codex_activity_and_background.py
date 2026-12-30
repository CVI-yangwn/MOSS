"""Regression tests for Claude Code & Codex breathing, running, and background/subagent tracking."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from types import SimpleNamespace

from starlette.requests import Request

from moss import background_tasks as bt
from moss import session_manager as sm
from moss import session_status as st
from moss import subagents as sa
from moss.api import activity as activity_mod
from moss.api import agent as agent_api
from moss.api import ws as ws_mod


def _setup_clean():
    st._scans.clear()
    bt._found.clear()
    bt._CODEX_SUBAGENT_INDEX_CACHE.clear()


def test_claude_all_six_spinner_frames_vs_done_summary(monkeypatch):
    """All 6 Claude Code spinner frames (`·`, `✢`, `✳`, `✶`, `✻`, `✽`) keep pane busy; past-tense `done` is idle."""
    screen = {"text": ""}
    monkeypatch.setattr(
        sm.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=screen["text"]),
    )

    for frame in ("·", "✢", "✳", "✶", "✻", "✽"):
        screen["text"] = (
            f"  {frame} Thinking…\n"
            "  ─────────────────────────────\n"
            "  ❯ \n"
            "  ─────────────────────────────\n"
            "    ⏵⏵ auto mode on (shift+tab to cycle)\n"
        )
        assert sm.is_tmux_pane_explicitly_busy("demo:0") is True, f"missed busy frame {frame!r}"
        assert sm.check_tmux_idle("sid-1", "demo:0") is False, f"wrongly idle on frame {frame!r}"

    # Past-tense summary + idle prompt with `·` in status bar must be idle
    screen["text"] = (
        "  ✻ Cooked for 10m 0s · done 11:47 AM\n"
        "  ─────────────────────────────\n"
        "  ❯ \n"
        "  ─────────────────────────────\n"
        "    ⏵⏵ auto mode on · 1 shell · ← 1 agent · ↓ to manage\n"
    )
    assert sm.is_tmux_pane_explicitly_busy("demo:0") is False
    assert sm.check_tmux_idle("sid-1", "demo:0") is True


def test_claude_post_clear_surviving_fd_tasks_and_daemon_filtering(tmp_path, monkeypatch):
    """Background shells started before /clear remain visible via child FDs, while dev servers mark isDaemon."""
    _setup_clean()
    tmp_claude = tmp_path / "claude-1000"
    old_sid = "11111111-1111-4111-8111-111111111111"
    new_sid = "22222222-2222-4222-8222-222222222222"
    tasks_dir = tmp_claude / "-repo" / old_sid / "tasks"
    tasks_dir.mkdir(parents=True)
    batch_out = tasks_dir / "bgbatch1.output"
    daemon_out = tasks_dir / "bgdev1.output"
    batch_out.write_text("epoch 3/10\n", encoding="utf-8")
    daemon_out.write_text("VITE v6 ready on 4173\n", encoding="utf-8")

    proj_dir = tmp_path / "projects" / "-repo"
    proj_dir.mkdir(parents=True)
    old_jsonl = proj_dir / f"{old_sid}.jsonl"
    old_records = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "tu_batch", "name": "Bash", "input": {"command": "P=$(cat /tmp/job.pid); while kill -0 $P; do sleep 30; done", "description": "Monitor eval job"}},
                    {"type": "tool_use", "id": "tu_dev", "name": "Bash", "input": {"command": "npm run dev -- --port 4173", "description": "Preview server"}},
                ]
            },
        },
        {
            "type": "user",
            "timestamp": "2026-12-12T01:00:00Z",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_batch", "content": f"Command running in background with ID: bgbatch1. Output is being written to: {batch_out}"}]},
        },
        {
            "type": "user",
            "timestamp": "2026-12-12T01:01:00Z",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "tu_dev", "content": f"Command running in background with ID: bgdev1. Output is being written to: {daemon_out}"}]},
        },
    ]
    old_jsonl.write_text("\n".join(json.dumps(r) for r in old_records) + "\n", encoding="utf-8")

    # /clear creates a brand-new session transcript without the earlier task start records
    new_jsonl = proj_dir / f"{new_sid}.jsonl"
    new_jsonl.write_text(
        json.dumps({"type": "user", "timestamp": "2026-12-12T02:00:00Z", "message": {"role": "user", "content": "<command-name>/clear</command-name>"}}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(bt, "_TMP_ROOT", str(tmp_claude))
    monkeypatch.setattr(
        bt,
        "_claude_live_fd_tasks",
        lambda _pid: {
            "bgbatch1": {
                "kid": 5001,
                "slug": "-repo",
                "originSid": old_sid,
                "outputPath": str(batch_out),
                "fdPath": str(batch_out),
                "deleted": False,
            },
            "bgdev1": {
                "kid": 5002,
                "slug": "-repo",
                "originSid": old_sid,
                "outputPath": str(daemon_out),
                "fdPath": str(daemon_out),
                "deleted": False,
            },
        },
    )
    monkeypatch.setattr(bt, "child_cmdlines", lambda _pid: ["zsh -c snapshot", "zsh -c snapshot"])
    monkeypatch.setattr(bt, "descendant_cmdlines", lambda _pid, limit=300: ["sleep 30", "vite --port 4173"])

    rows = bt.list_background_tasks(str(new_jsonl), alive=True, pid=999)
    by_id = {r["taskId"]: r for r in rows}
    assert set(by_id) == {"bgbatch1", "bgdev1"}
    assert by_id["bgbatch1"]["status"] == "running" and by_id["bgbatch1"]["isDaemon"] is False
    assert by_id["bgbatch1"]["description"] == "Monitor eval job"
    assert by_id["bgdev1"]["status"] == "running" and by_id["bgdev1"]["isDaemon"] is True

    # Output of surviving post-/clear task is still readable
    out_read = bt.read_output(str(new_jsonl), "bgbatch1", pid=999)
    assert out_read and out_read["text"] == "epoch 3/10\n"

    # session_background_activity excludes daemon server from busy lock count, counting only batch task
    bg_summary = activity_mod.session_background_activity(
        {"alive": True, "pid": 999, "jsonlPath": str(new_jsonl)}, new_sid, "claude", "androidworld:5.0"
    )
    assert bg_summary["background"] == 1
    assert bg_summary["detail"] == "1 background task(s) running"


def test_claude_local_slash_and_compaction_do_not_trigger_phantom_running(monkeypatch):
    """Local /model, /clear, /compact summary, and user interrupt records must not report running=True."""
    cases = [
        # /model local command records
        [
            {"role": "assistant", "content": "All done.", "uuid": "a1"},
            {"role": "user", "content": "<local-command-caveat>The command below was run directly in Claude Code</local-command-caveat>"},
            {"role": "user", "content": "<command-name>/model</command-name>\n<command-message>model</command-message>\n<command-args></command-args>"},
            {"role": "user", "content": "<local-command-stdout>Set model to `Sonnet 5.5`</local-command-stdout>"},
        ],
        # /clear formatted record
        [
            {"role": "user", "content": "/clear — 上下文已清空"},
        ],
        # /compact continuation summary
        [
            {"role": "user", "content": "/compact"},
            {"role": "user", "content": "This session is being continued from a previous conversation that ran out of context. Summary..."},
            {"role": "user", "content": "<local-command-stdout>Compacted (ctrl+o to see full summary)</local-command-stdout>"},
        ],
        # Esc interrupt after tool_use
        [
            {"role": "user", "content": "Run slow job"},
            {"role": "assistant", "content": "", "parts": [{"type": "tool_use", "id": "tu_1", "name": "Bash"}]},
            {"role": "user", "content": "[Request interrupted by user for tool use]"},
        ],
    ]
    for idx, messages in enumerate(cases):
        monkeypatch.setattr(
            activity_mod,
            "get_agent_history",
            lambda _sid, _lim=12, _off=0, _h=None, m=messages: {"success": True, "messages": m},
        )
        tstate = activity_mod._transcript_turn_state(f"s-{idx}", "claude")
        assert tstate is not None and tstate["running"] is False, f"case {idx} falsely reported running"


def test_claude_subagents_settle_when_dead_or_reply_finished_without_notification(tmp_path):
    """Unnotified subagents stop immediately when session is dead or reply settled >30s ago."""
    _setup_clean()
    project = tmp_path / "projects" / "-repo"
    (project / "p1" / "subagents").mkdir(parents=True)
    parent = project / "p1.jsonl"
    parent.write_text("", encoding="utf-8")

    sa_file = project / "p1" / "subagents" / "agent-sub1.jsonl"
    sa_file.write_text(
        json.dumps({"type": "user", "isSidechain": True, "timestamp": "2026-12-12T00:00:00Z", "message": {"role": "user", "content": "audit"}}) + "\n"
        + json.dumps({"type": "assistant", "isSidechain": True, "timestamp": "2026-12-12T00:00:10Z", "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": "Audit complete."}], "usage": {"input_tokens": 100}}}) + "\n",
        encoding="utf-8",
    )
    os.utime(sa_file, (1000, 1000))

    # Within 30s grace window while alive -> still running
    assert sa.list_subagents(str(parent), now=1010, alive=True)[0]["status"] == "running"
    # Past 30s with final plain assistant text and no notification -> settled to stopped (no 10-min phantom busy)
    assert sa.list_subagents(str(parent), now=1045, alive=True)[0]["status"] == "stopped"
    # Dead parent session -> immediately stopped even at 1s
    assert sa.list_subagents(str(parent), now=1001, alive=False)[0]["status"] == "stopped"


def test_codex_code_mode_background_tasks_quota_cap_and_daemon_exclusion(tmp_path, monkeypatch):
    """Modern Codex custom_tool_call:exec JSON chunks track background tasks, cap stale short probes, and flag daemons."""
    _setup_clean()
    rollout = tmp_path / "rollout-2026-12-12T10-00-00-01a26ab6-30ee-7442-9135-a6d7f50010e4.jsonl"
    records = [
        # Old short-probe task ("sed -i" -> probe len 6 < 8) whose process already exited without a write_stdin exit chunk
        {
            "timestamp": "2026-12-12T01:00:00Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "c_sed",
                "input": 'const r = await tools.exec_command({cmd:"sed -i \'s/a/b/\' app.ts && tsc",yield_time_ms:1000});',
            },
        },
        {
            "timestamp": "2026-12-12T01:00:01Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "c_sed",
                "output": [
                    {"type": "input_text", "text": "Script completed\nWall time 1.0 seconds\nOutput:\n"},
                    {"type": "input_text", "text": json.dumps({"chunk_id": "ch1", "session_id": 93740, "output": "compiling...\n"})},
                ],
            },
        },
        # Live dev server (daemon)
        {
            "timestamp": "2026-12-12T01:02:00Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "c_dev",
                "input": 'const r = await tools.exec_command({cmd:"npm run dev -- --port 4173",yield_time_ms:1000});',
            },
        },
        {
            "timestamp": "2026-12-12T01:02:01Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "c_dev",
                "output": json.dumps([
                    {"type": "input_text", "text": "Script completed\nWall time 1.0 seconds\nOutput:\n"},
                    {"type": "input_text", "text": json.dumps({"chunk_id": "ch2", "session_id": 9082, "output": "VITE ready\n"})},
                ]),
            },
        },
        # Live batch training task
        {
            "timestamp": "2026-12-12T01:03:00Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "c_train",
                "input": 'const r = await tools.exec_command({cmd:"python evaluate_benchmark.py --full",yield_time_ms:1000});',
            },
        },
        {
            "timestamp": "2026-12-12T01:03:01Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "c_train",
                "output": [
                    {"type": "input_text", "text": "Script completed\nWall time 1.0 seconds\nOutput:\n"},
                    {"type": "input_text", "text": json.dumps({"chunk_id": "ch3", "session_id": 9500, "output": "step 10/100\n"})},
                ],
            },
        },
    ]
    rollout.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

    # Only 2 user children are alive under codex (the dev server + the benchmark script),
    # plus codex-code-mode and app-server-daemon internal sidecars.
    assert bt._INTERNAL_SIDECAR_RE.search("/home/u/.moss/codex/packages/app-server-daemon/releases/0.169.0/app-server-daemon")
    assert bt._INTERNAL_SIDECAR_RE.search("/usr/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe daemon run --origin transient")
    monkeypatch.setattr(
        bt,
        "descendant_cmdlines",
        lambda _pid, limit=300: [
            "/usr/lib/codex/codex-code-mode",
            "/home/u/.moss/codex/packages/app-server-daemon/releases/0.169.0/app-server-daemon",
            "/bin/sh -c npm run dev -- --port 4173",
            "node vite --port 4173",
            "/bin/sh -c python evaluate_benchmark.py --full",
            "python evaluate_benchmark.py --full",
        ],
    )
    monkeypatch.setattr(
        bt,
        "_codex_direct_user_children",
        lambda _pid: [
            (701, "npm run dev -- --port 4173"),
            (702, "python evaluate_benchmark.py --full"),
        ],
    )

    rows = bt.list_codex_background(str(rollout), alive=True, pid=4000)
    by_id = {r["taskId"]: r for r in rows}
    assert by_id["93740"]["status"] == "stopped"  # capped out because both live children are claimed
    assert by_id["9082"]["status"] == "running" and by_id["9082"]["isDaemon"] is True
    assert by_id["9500"]["status"] == "running" and by_id["9500"]["isDaemon"] is False
    assert bt.read_codex_output(str(rollout), "9500")["text"] == "step 10/100\n"

    # Now finish the batch task via write_stdin exit_code=0; only the daemon dev server remains.
    finish_records = [
        {
            "timestamp": "2026-12-12T01:05:00Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "c_poll",
                "input": "const r = await tools.write_stdin({session_id:9500,chars:\"\",yield_time_ms:1000});",
            },
        },
        {
            "timestamp": "2026-12-12T01:05:01Z",
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "c_poll",
                "output": [
                    {"type": "input_text", "text": "Script completed\n"},
                    {"type": "input_text", "text": json.dumps({"chunk_id": "ch4", "exit_code": 0, "output": "done!\n"})},
                ],
            },
        },
    ]
    with open(rollout, "a", encoding="utf-8") as f:
        f.write("\n".join(json.dumps(r) for r in finish_records) + "\n")
    monkeypatch.setattr(bt, "_codex_direct_user_children", lambda _pid: [(701, "npm run dev -- --port 4173")])

    rows2 = bt.list_codex_background(str(rollout), alive=True, pid=4000)
    by_id2 = {r["taskId"]: r for r in rows2}
    assert by_id2["9500"]["status"] == "completed" and by_id2["9500"]["exitCode"] == 0

    # With only the daemon dev server running, session_background_activity reports 0 locking tasks.
    bg_act = activity_mod.session_background_activity(
        {"alive": True, "pid": 4000, "jsonlPath": str(rollout)}, "codex-sid", "codex", ""
    )
    assert bg_act["background"] == 0 and bg_act["detail"] == ""


def test_codex_long_turn_past_180s_stays_busy_while_pane_explicitly_working(tmp_path, monkeypatch):
    """A >180s thinking/tool step must stay busy when TUI visibly shows `Working (... • esc to interrupt)`."""
    _setup_clean()
    rollout = tmp_path / "rollout-long.jsonl"
    rollout.write_text(
        json.dumps({"timestamp": "2026-12-12T14:00:00Z", "type": "event_msg", "payload": {"type": "task_started"}}) + "\n",
        encoding="utf-8",
    )
    stale_time = time.time() - 400  # 400s > CODEX_STALE_TURN_SECONDS (180s)
    os.utime(rollout, (stale_time, stale_time))

    monkeypatch.setattr(activity_mod, "_codex_rollout", lambda _s, _t: str(rollout))
    # When pane visibly shows Working (... • esc to interrupt), turn stays running!
    turn_active = activity_mod._codex_turn_state({"jsonlPath": str(rollout)}, "society_2:7", pane_explicitly_busy=True)
    assert turn_active and turn_active["running"] is True

    # When pane is NO longer explicitly busy (aborted turn left at idle prompt >180s), stale guard clears it.
    turn_aborted = activity_mod._codex_turn_state({"jsonlPath": str(rollout)}, "society_2:7", pane_explicitly_busy=False)
    assert turn_aborted and turn_aborted["running"] is False

    # Same protection in WebSocket _codex_activity_detail:
    monkeypatch.setattr("moss.session_manager.is_tmux_pane_explicitly_busy", lambda _t: True)
    monkeypatch.setattr("moss.session_manager.resolve_codex_pid_for_tmux", lambda _t: 0)
    act, started, _detail, _bg = ws_mod._codex_activity_detail(str(rollout), "sid-long", "society_2:7", pid=0)
    assert act == "busy" and started == "2026-12-12T14:00:00Z"


def test_codex_subagents_discovery_history_and_api_endpoints(tmp_path, monkeypatch):
    """Codex `spawn_agent` subagent rollouts (even with >16KB first-line system prompts) are listed & readable."""
    _setup_clean()
    sessions_dir = tmp_path / "codex" / "sessions" / "2026" / "12" / "12"
    sessions_dir.mkdir(parents=True)
    parent_sid = "01a20000-0000-7000-8000-000000000001"
    sub_sid = "01a20000-0000-7000-8000-000000000002"

    parent_path = sessions_dir / f"rollout-2026-12-12T10-00-00-{parent_sid}.jsonl"
    parent_records = [
        {"type": "session_meta", "payload": {"id": parent_sid, "cwd": "/repo", "timestamp": "2026-12-12T10:00:00Z"}},
        {
            "timestamp": "2026-12-12T10:01:00Z",
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "spawn_agent",
                "call_id": "call_spawn_1",
                "arguments": json.dumps({"task_name": "audit_auth", "message": "Check auth edge cases"}),
            },
        },
    ]
    parent_path.write_text("\n".join(json.dumps(r) for r in parent_records) + "\n", encoding="utf-8")

    # Subagent rollout with a 20KB base_instructions field before `source.subagent` (exceeding 8KB!)
    sub_path = sessions_dir / f"rollout-2026-12-12T10-01-01-{sub_sid}.jsonl"
    sub_records = [
        {
            "type": "session_meta",
            "payload": {
                "id": sub_sid,
                "parent_thread_id": parent_sid,
                "timestamp": "2026-12-12T10:01:01Z",
                "cwd": "/repo",
                "base_instructions": {"text": "X" * 20000},
                "source": {
                    "subagent": {
                        "thread_spawn": {
                            "parent_thread_id": parent_sid,
                            "depth": 1,
                            "agent_path": "/root/audit_auth",
                            "agent_nickname": "Nova",
                            "agent_role": "reviewer",
                        }
                    }
                },
            },
        },
        {"timestamp": "2026-12-12T10:01:02Z", "type": "turn_context", "payload": {"model": "gpt-6-astra", "effort": "high"}},
        {"timestamp": "2026-12-12T10:01:02Z", "type": "event_msg", "payload": {"type": "task_started"}},
        {"timestamp": "2026-12-12T10:01:03Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Check auth edge cases"}},
    ]
    sub_path.write_text("\n".join(json.dumps(r) for r in sub_records) + "\n", encoding="utf-8")

    subs_running = bt.list_codex_subagents(str(parent_path), alive=True)
    assert len(subs_running) == 1
    assert subs_running[0]["agentId"] == sub_sid
    assert subs_running[0]["status"] == "running"
    assert "Nova (audit_auth)" in subs_running[0]["description"]
    assert subs_running[0]["toolUseId"] == "call_spawn_1"

    # session_background_activity includes running Codex subagent
    bg_act = activity_mod.session_background_activity(
        {"alive": True, "pid": 0, "jsonlPath": str(parent_path)}, parent_sid, "codex", ""
    )
    assert bg_act["subagents"] == 1
    assert "1 subagent(s) running" in bg_act["detail"]

    # Complete the subagent turn and verify API endpoints
    with open(sub_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"timestamp": "2026-12-12T10:02:00Z", "type": "event_msg", "payload": {"type": "agent_message", "message": "Auth looks solid."}}) + "\n")
        f.write(json.dumps({"timestamp": "2026-12-12T10:02:01Z", "type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "Auth looks solid."}}) + "\n")

    meta = {"sessionId": parent_sid, "harness": "codex", "cwd": "/repo", "alive": True, "jsonlPath": str(parent_path)}
    monkeypatch.setattr(agent_api, "get_cached_agent_session", lambda sid, h=None: meta if sid == parent_sid else None)
    monkeypatch.setattr(agent_api, "can_read_session", lambda _m, _u: True)
    monkeypatch.setattr("moss.session_manager.resolve_codex_pid_for_tmux", lambda _t: 0)

    scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "server": ("testserver", 80), "scheme": "http", "query_string": b""}
    async def _recv():
        return {"type": "http.request", "body": b"", "more_body": False}
    req = Request(scope, _recv)

    resp_list = asyncio.run(agent_api.list_session_subagents(parent_sid, req, "codex"))
    listed = json.loads(resp_list.body)
    assert resp_list.status_code == 200 and listed["subagents"][0]["status"] == "completed"

    resp_hist = asyncio.run(agent_api.subagent_history(parent_sid, sub_sid, req, 200, 0, "codex"))
    hist_data = json.loads(resp_hist.body)
    assert resp_hist.status_code == 200 and hist_data["total"] >= 2


def test_background_only_reports_background_not_busy_for_claude_and_codex(monkeypatch):
    """When main turn is idle and only background shell/subagent runs, status is 'background', not 'busy'/'working'."""
    from moss.core import state as core_state
    from moss.api import sessions as sessions_api
    from moss.auth import CurrentUser

    # 1. /api/agent/sessions/{sid}/status returns status="background" for Claude & Codex with live bg tasks.
    for harness, sid in (("claude", "cl-bg-1"), ("codex", "cx-bg-1")):
        meta = {"sessionId": sid, "harness": harness, "cwd": "/repo", "alive": True, "tmuxSession": "demo:1"}
        monkeypatch.setattr(agent_api, "get_cached_agent_session", lambda s, h=None, m=meta, exp=sid: m if s == exp else None)
        monkeypatch.setattr(agent_api, "can_read_session", lambda _m, _u: True)
        monkeypatch.setattr(sm, "cached_tmux_waiting", lambda _t: None)
        monkeypatch.setattr(
            activity_mod,
            "session_background_activity",
            lambda _m, _sid, _h, _t: {"background": 2, "subagents": 0, "compressing": False, "detail": "2 background task(s) running"},
        )
        key = f"{harness}:{sid}"
        core_state.global_activity.pop(key, None)
        core_state.global_activity_bg.pop(key, None)
        core_state.global_activity_detail.pop(key, None)

        scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "server": ("testserver", 80), "scheme": "http", "query_string": b""}
        async def _recv():
            return {"type": "http.request", "body": b"", "more_body": False}
        req = Request(scope, _recv)

        resp = asyncio.run(agent_api.status(sid, req, harness))
        body = json.loads(resp.body)
        assert body["status"] == "background", f"{harness} bg-only should report 'background', got {body['status']}"
        assert body["backgroundRunning"] == 2
        assert "2 background task(s) running" in body["activityDetail"]

        # When foreground IS busy (global_activity == 'busy'), status stays 'busy' even if bg tasks also run.
        core_state.global_activity[key] = "busy"
        resp_busy = asyncio.run(agent_api.status(sid, req, harness))
        body_busy = json.loads(resp_busy.body)
        assert body_busy["status"] == "busy"
        core_state.global_activity.pop(key, None)

    # 2. /api/tmux/tree maps global_activity='background' -> runtime='background' (not 'working').
    core_state.global_activity["claude:cl-tree-bg"] = "background"
    core_state.global_activity_detail["claude:cl-tree-bg"] = "1 background task(s) running"
    core_state.global_activity_bg["claude:cl-tree-bg"] = {"background": 1, "subagents": 0}
    try:
        monkeypatch.setattr(sessions_api, "current_user", lambda _r: CurrentUser("user:alice", "alice", True))
        monkeypatch.setattr(sessions_api, "list_tmux_sessions", lambda force=False: [{"name": "aw", "cwd": "/repo"}])
        monkeypatch.setattr(
            sessions_api,
            "_tmux_windows_by_session",
            lambda: {"aw": [{"index": 2, "name": "batching", "windowId": "@3", "paneId": "%4", "cwd": "/repo", "panes": 1}]},
        )
        monkeypatch.setattr(
            sessions_api,
            "list_tmux_agent_sessions",
            lambda _u: [{"sessionId": "cl-tree-bg", "harness": "claude", "title": "batch", "tmuxSession": "aw:2", "tmuxWindowId": "@3", "tmuxPaneId": "%4"}],
        )
        monkeypatch.setattr(sessions_api, "_pane_claude_sessions", lambda: {})
        req_tree = SimpleNamespace(query_params={}, headers={}, cookies={})
        tree_resp = asyncio.run(sessions_api.tmux_tree(req_tree, force_refresh=False, check_window=None))
        tree = json.loads(tree_resp.body)
        ag = tree[0]["windows"][0]["agent"]
        assert ag["runtime"] == "background"
        assert ag["backgroundRunning"] == 1
    finally:
        core_state.global_activity.pop("claude:cl-tree-bg", None)
        core_state.global_activity_detail.pop("claude:cl-tree-bg", None)
        core_state.global_activity_bg.pop("claude:cl-tree-bg", None)


def test_index_html_scripts_syntax_valid(tmp_path):
    """Verify all <script> blocks in static/index.html pass `node --check`."""
    html_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "moss", "static", "index.html")
    with open(html_path, encoding="utf-8") as f:
        html = f.read()
    scripts = re.findall(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", html, flags=re.I)
    assert scripts, "Expected inline script blocks in index.html"
    for idx, code in enumerate(scripts):
        if not code.strip():
            continue
        js_file = tmp_path / f"block_{idx}.js"
        js_file.write_text(code, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True, timeout=15)
        assert proc.returncode == 0, f"JS syntax error in script block {idx}: {proc.stderr}"
