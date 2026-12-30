import time
from types import SimpleNamespace

from moss.api import activity, alerts


def test_pane_targets_bare_name_maps_to_active_window(monkeypatch):
    out = "society\t0.0\t0\t1\nsociety\t2.0\t1\t1\nsociety\t2.1\t1\t0\n"
    monkeypatch.setattr(activity.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=out))
    t = activity._pane_targets()
    assert t["society"] == "society:2.0"
    assert t["society:2.0"] == "society:2.0"


def test_viewing_publishes_dismiss_for_the_session(monkeypatch):
    import asyncio
    from moss.event_bus import event_bus

    class Req:
        async def json(self):
            return {"sessionIds": ["s1", "s2"], "harness": "claude"}

    monkeypatch.setattr(alerts, "current_user", lambda r: SimpleNamespace(user_id="u1", is_admin=False))

    async def run():
        q = await event_bus.subscribe(replay_since=time.time())
        await alerts.alerts_viewing(Req())
        return q.get_nowait()

    ev = asyncio.run(run())
    assert ev["type"] == "alert.dismiss" and ev["sessionIds"] == ["s1", "s2"]
    assert alerts.session_link({"localSessionId": "s1", "harness": "claude"}) == "?session=s1&harness=claude"


def test_codex_turn_follows_task_events(tmp_path):
    import json
    from moss.session_status import codex_turn

    def ev(kind, **kw):
        return json.dumps({"timestamp": "t", "type": "event_msg", "payload": {"type": kind, **kw}}) + "\n"

    path = tmp_path / "rollout.jsonl"
    path.write_text(ev("task_started"))
    assert codex_turn(str(path))["running"] is True
    with open(path, "a") as f:
        f.write(ev("task_complete", last_agent_message="done: all green"))
    turn = codex_turn(str(path))
    assert turn["running"] is False and turn["reply"] == "done: all green"
    with open(path, "a") as f:
        f.write(ev("task_started"))
        f.write(ev("turn_aborted"))
    turn = codex_turn(str(path))
    assert turn["running"] is False and turn["reply"] == ""


def test_alert_text_prefers_the_event_summary():
    import asyncio
    title, body = asyncio.run(alerts.alert_text({
        "type": "session.completed", "cwdShort": "society", "sessionId": "tmux:x",
        "summary": "已完成。第二句不该出现", "harness": "codex"}))
    assert title == "society 任务完成" and body == "已完成。"


def test_codex_model_nudge_is_a_waiting_prompt():
    from moss import session_manager as sm
    screen = "Introducing GPT-6-Astra\n› 1. Try new model\n  2. Use existing model\n"
    hits = [kind for pattern, kind, _ in sm._WAITING_PATTERNS if pattern.search(screen)]
    assert "choice" in hits


def test_process_start_epoch_and_iso_helpers():
    import os
    import time
    from moss.session_manager import _iso_epoch, _process_start_epoch
    born = _process_start_epoch(os.getpid())
    assert 0 < born <= time.time()
    assert _process_start_epoch(2 ** 22 + 12345) == 0.0
    assert _iso_epoch("2026-11-19T08:03:14.000Z") > 0 and _iso_epoch(None) == 0.0


def test_a_finished_codex_turn_is_announced_once():
    turn = {"path": "/r.jsonl", "completedAt": "2026-11-19T10:00:00Z", "reply": "x"}
    assert activity._first_announcement(turn) is True
    assert activity._first_announcement(dict(turn)) is False
    assert activity._first_announcement({**turn, "completedAt": "2026-11-19T10:05:00Z"}) is True
    assert activity._first_announcement(None) is True  # non-Codex: nothing to compare


def test_codex_tool_calls_read_like_claude_ones():
    import json
    from moss.session_manager import _codex_tool_view
    name, summary = _codex_tool_view("exec", 'text(await tools.exec_command({cmd:"git status --short","max_output_tokens":500}));')
    assert name == "Bash" and json.loads(summary)["command"] == "git status --short"
    name, summary = _codex_tool_view("exec", 'const cmds = [\n"ls -la",\n"sed -n \'1,5p\' a.py",\n];\nfor (const c of cmds) text(await tools.exec_command({cmd:c}));')
    assert name == "Bash" and json.loads(summary)["command"] == "ls -la\nsed -n '1,5p' a.py"
    name, summary = _codex_tool_view("exec", 'text(await tools.apply_patch("*** Begin Patch\\n*** Update File: /a/b/c.py\\n@@\\n-x\\n+y\\n*** End Patch"));')
    assert name == "Edit" and "c.py" in json.loads(summary)["description"]
    assert _codex_tool_view("exec", "text(1+1)") == ("exec", "text(1+1)")  # unknown code stays as it was


def test_rollout_goes_to_the_window_born_last_before_it(monkeypatch):
    """Two Codex windows in one cwd: a new rollout belongs to the window that started just before it."""
    from moss import session_manager as sm
    births = {101: 1000.0, 202: 2000.0}
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: births.get(pid, 0.0))

    def iso(t):
        import datetime
        return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()

    # Mirrors the matching block: windows (born, target, cwd) and rollouts.
    windows = [(births[101], "s:1", "/w"), (births[202], "s:2", "/w")]
    rollouts = [{"sessionId": "old", "cwd": "/w", "startedAt": iso(1010)},
                {"sessionId": "new", "cwd": "/w", "startedAt": iso(2030)}]
    owned = {}
    for r in rollouts:
        started = sm._iso_epoch(r["startedAt"])
        owners = [w for w in windows if w[2] == r["cwd"] and w[0] - 5 <= started]
        owned.setdefault(max(owners)[1], []).append(r["sessionId"])
    assert owned == {"s:1": ["old"], "s:2": ["new"]}


def test_codex_footer_names_the_thread(monkeypatch, tmp_path):
    """The footer title plus Codex's session_index identify a pane's thread exactly."""
    import json
    from types import SimpleNamespace
    from moss import session_manager as sm
    (tmp_path / "session_index.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"id": "a", "thread_name": "补写项目方法及LLM分支"},
        {"id": "b", "thread_name": "review query"},
        {"id": "b", "thread_name": "review query pipeline"},  # renamed: latest wins
        {"id": "c", "thread_name": "同名"}, {"id": "d", "thread_name": "同名"},
        {"id": "e", "thread_name": "清理下这个项目的分支。你现列举分支，然后观察哪些分支是已经合到主分支中的"},
    ]) + "\n")
    monkeypatch.setattr(sm, "_codex_home_of_pane", lambda pid: str(tmp_path))
    screens = {
        "s:1": "› Ask Codex to do anything\n  GPT-6-Sol high Fast · /w/society · 补写项目方法及LLM分支\n  ← for agents\n",
        # a narrow pane breaks the footer itself
        "s:2": "  GPT-6-Astra xhigh · /workspace/alice/\n  project · review query pipeline\n  ? for shortcuts\n",
        "s:3": "  GPT-6 high · /w · 同名\n",
        "s:4": "$ ls\n",
        "s:5": "  GPT-6-Sol medium · /w/society · 清理下这个项目的分支。你现列举分支，然后观察哪\n"
               "  些分支是已经合到主分支中的\n  ← for agents · ? for shortcuts\n",
    }
    monkeypatch.setattr(sm.subprocess, "run", lambda argv, **k: SimpleNamespace(stdout=screens[argv[3]], returncode=0))
    assert sm._codex_id_from_footer("s:1", 1) == "a"
    assert sm._codex_id_from_footer("s:2", 1) == "b"
    assert sm._codex_id_from_footer("s:3", 1) is None   # ambiguous title: fall back, don't guess
    assert sm._codex_id_from_footer("s:4", 1) is None   # no Codex footer
    assert sm._codex_id_from_footer("s:5", 1) == "e"  # hard-wrapped title has no ellipsis


def test_codex_activity_trusts_the_rollout_over_the_pane(tmp_path, monkeypatch):
    import json
    from moss.api import ws
    from moss import session_manager as sm

    def ev(kind, ts):
        return json.dumps({"timestamp": ts, "type": "event_msg", "payload": {"type": kind}}) + "\n"

    path = tmp_path / "rollout.jsonl"
    # The pane looks busy ("1 background terminal running") the whole time.
    monkeypatch.setattr(sm, "check_tmux_idle", lambda *a: False)
    path.write_text(ev("task_started", "2026-11-23T11:42:50.000Z"))
    assert ws._codex_activity(str(path), "x", "t") == ("busy", "2026-11-23T11:42:50.000Z")
    with open(path, "a") as f:
        f.write(ev("task_complete", "2026-11-23T11:50:00.000Z"))
    assert ws._codex_activity(str(path), "x", "t") == ("idle", None)
    # No rollout at all: only the pane can tell.
    assert ws._codex_activity("", "x", "t") == ("busy", None)


def test_codex_slash_pickers_are_panels():
    from moss import session_manager as sm
    model = ("  Select Model and Effort\n\n\n  1. GPT-6.1-Sol    Latest\n› 2. GPT-6-Astra (current)  Frontier\n"
             "  3. GPT-6-Sol    Previous\n\n  enter select · esc back\n")
    effort = "  Select Reasoning Level\n› 3. High (current)\n  enter default · s session · esc back\n"
    resume = " Resume a previous session\n enter resume   esc exit   ^c exit\n"
    for screen in (model, effort, resume):
        assert "panel" in [k for p, k, _ in sm._WAITING_PATTERNS if p.search(screen)], screen
    idle = "› Ask Codex to do anything\n  GPT-6-Astra high · /tmp\n  ← for agents · ? for shortcuts\n"
    busy = "• Working (2s • esc to interrupt)\n"
    for screen in (idle, busy):
        assert "panel" not in [k for p, k, _ in sm._WAITING_PATTERNS if p.search(screen)]


def test_transcript_completion_dedupe_blocks_running_and_flicker(monkeypatch):
    activity._announced_turn_fp.clear()
    # 1. Agent still running (last non-tool message is user) -> never announce
    monkeypatch.setattr(
        activity,
        "get_agent_history",
        lambda sid, limit=12, offset=0, h=None: {
            "success": True,
            "messages": [
                {"role": "assistant", "content": "上一轮回复", "id": "m1"},
                {"role": "user", "content": "帮我跑长任务", "id": "m2"},
                {"role": "assistant", "content": "running...", "isToolOutput": True},
            ],
        },
    )
    st_running = activity._transcript_turn_state("agy-123", "agy")
    assert st_running["running"] is True
    assert activity._should_announce_transcript_completion("agy:agy-123", st_running) is False

    # 2. Real assistant reply lands -> announce ONCE, then suppress repeated flickers
    monkeypatch.setattr(
        activity,
        "get_agent_history",
        lambda sid, limit=12, offset=0, h=None: {
            "success": True,
            "messages": [
                {"role": "user", "content": "帮我跑长任务", "id": "m2"},
                {"role": "assistant", "content": "长任务全部完成。", "id": "m3"},
            ],
        },
    )
    st_done = activity._transcript_turn_state("agy-123", "agy")
    assert st_done["running"] is False
    # Read-only check does not mutate until _record_announced_turn_fp is called after publish
    assert activity._should_announce_transcript_completion("agy:agy-123", st_done) is True
    assert activity._should_announce_transcript_completion("agy:agy-123", st_done) is True
    activity._record_announced_turn_fp("agy:agy-123", st_done)
    assert activity._should_announce_transcript_completion("agy:agy-123", st_done) is False

    # Unknown/failed transcript fetch defaults to NOT announcing; empty user message still marks running
    assert activity._should_announce_transcript_completion("agy:agy-123", None) is False
    monkeypatch.setattr(
        activity,
        "get_agent_history",
        lambda sid, limit=12, offset=0, h=None: {
            "success": True,
            "messages": [
                {"role": "assistant", "content": "旧回复", "id": "m3"},
                {"role": "user", "content": ""},
            ],
        },
    )
    assert activity._transcript_turn_state("agy-123", "agy")["running"] is True

    # 3. Brand new reply -> announces once again
    monkeypatch.setattr(
        activity,
        "get_agent_history",
        lambda sid, limit=12, offset=0, h=None: {
            "success": True,
            "messages": [
                {"role": "user", "content": "再查一下", "id": "m4"},
                {"role": "assistant", "content": "第二轮也好了。", "id": "m5"},
            ],
        },
    )
    st_done2 = activity._transcript_turn_state("agy-123", "agy")
    assert activity._should_announce_transcript_completion("agy:agy-123", st_done2) is True
    activity._record_announced_turn_fp("agy:agy-123", st_done2)
    assert activity._should_announce_transcript_completion("agy:agy-123", st_done2) is False


def test_stale_non_running_pane_prevents_false_breathing_dot(monkeypatch):
    monkeypatch.setattr(
        activity,
        "get_agent_history",
        lambda sid, limit=12, offset=0, h=None: {
            "success": True,
            "messages": [{"role": "assistant", "content": "old done", "id": "m1"}],
        },
    )
    now = 2000.0
    # Stale idle session (>60s ago) whose tmux pane has no prompt (e.g. Jupyter log) -> treated as idle
    assert activity._is_stale_non_running_pane({"agentState": "idle", "lastActivity": 1800.0}, "agy-old", "agy", now) is True
    # Recently active (<60s ago) -> keep busy
    assert activity._is_stale_non_running_pane({"agentState": "idle", "lastActivity": 1970.0}, "agy-new", "agy", now) is False
    # Explicitly working agentState -> keep busy
    assert activity._is_stale_non_running_pane({"agentState": "working", "lastActivity": 1800.0}, "agy-work", "agy", now) is False


def test_frontend_alert_and_sessions_bidirectional_sync():
    import json
    import pathlib
    import re
    import subprocess

    html = pathlib.Path("moss/static/index.html").read_text(encoding="utf-8")
    assert "fromAlertSync = false" in html
    assert "void pollAlertEvents({ forceRetry: true });" in html
    assert "if (sawStateEvent) _syncSessionsAfterAlert();" in html

    m = re.search(
        r"(let _alertSince = null;[\s\S]*?async function pollAlertEvents\([\s\S]*?\n    \})\n    managedPoll\(pollAlertEvents",
        html,
    )
    assert m, "pollAlertEvents block not found in index.html"
    block = m.group(1)

    harness = f"""
const sharedViewMode = false;
const embedMode = false;
const eventsHandled = [];
const loadSessionsCalls = [];
let loadTmuxTreeCalls = 0;
function _alertEvent(ev) {{ eventsHandled.push(ev); }}
function loadSessions(opts) {{ loadSessionsCalls.push(opts || {{}}); }}
function loadTmuxTree() {{ loadTmuxTreeCalls += 1; }}

let fetchStep = 0;
let releaseFirstPoll = null;
async function fetch(url) {{
  fetchStep += 1;
  if (fetchStep === 1) {{
    return {{ ok: true, json: async () => [{{ timestamp: 100 }}] }};
  }}
  if (fetchStep === 2) {{
    // Hold the second poll in-flight so we can verify forceRetry queues a follow-up.
    await new Promise(resolve => {{ releaseFirstPoll = resolve; }});
    return {{ ok: true, json: async () => [] }};
  }}
  if (fetchStep === 3) {{
    return {{ ok: true, json: async () => [{{ id: 'e1', type: 'session.completed', timestamp: 105 }}] }};
  }}
  return {{ ok: true, json: async () => [] }};
}}

{block}

(async () => {{
  await pollAlertEvents(); // init cursor (_alertSince = 100)
  const p = pollAlertEvents(); // starts fetchStep 2 and pauses
  await new Promise(r => setTimeout(r, 10));
  await pollAlertEvents({{ forceRetry: true }}); // while active -> sets _alertPollQueued
  releaseFirstPoll();
  await p;
  await new Promise(r => setTimeout(r, 250)); // allow queued poll + 150ms _syncSessionsAfterAlert timer
  console.log(JSON.stringify({{
    fetchStep,
    eventsHandled,
    loadSessionsCalls,
    loadTmuxTreeCalls,
  }}));
}})();
"""
    res = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=True)
    out = json.loads(res.stdout.strip())
    assert out["fetchStep"] == 3
    assert [e["id"] for e in out["eventsHandled"]] == ["e1"]
    assert out["loadSessionsCalls"] == [{"fromAlertSync": True}]
    assert out["loadTmuxTreeCalls"] == 1


def test_background_runtime_still_marks_unread_and_allows_completion_alerts():
    import pathlib
    from moss.services.agent_sessions import session_attention

    sess_bg = {
        "alive": True,
        "runtimeStatus": "background",
        "lastActivity": "2026-12-18T03:53:44+00:00",
    }
    assert session_attention(sess_bg, "", "2026-12-18T03:50:00+00:00") == "unread"
    assert session_attention(sess_bg, "", "2026-12-18T03:53:44+00:00") == ""
    assert session_attention({**sess_bg, "runtimeStatus": "working"}, "", "2026-12-18T03:50:00+00:00") == ""

    src = pathlib.Path("moss/services/activity_monitor.py").read_text(encoding="utf-8")
    assert "settled = activity in {'idle', 'background'}" in src
    assert "and prev in {'idle', 'background'}" in src
    assert "(prev in {'busy', 'waiting'} and settled)" in src




def test_pending_placeholder_never_announces_a_completion(monkeypatch):
    """A pendingThread placeholder must not announce, even though tmux:* ids normally do."""
    import asyncio
    from moss.api import activity as activity_mod
    from moss.core.state import global_activity

    published = []

    async def fake_publish(ev, *, record=True):
        published.append(ev)
        return {**ev, "id": "e1", "timestamp": time.time()}

    pending = {
        "sessionId": "tmux:monitor:6", "localSessionId": "tmux:monitor:6",
        "globalSessionId": "local:codex:tmux:monitor:6", "harness": "codex",
        "alive": True, "inTmux": "monitor:6", "pendingThread": True,
        "cwdShort": "demo", "lastActivity": None, "messageCount": 0,
    }
    key = "codex:tmux:monitor:6"
    global_activity[key] = "busy"
    activity_mod._observed_turn_stamp[key] = (("", 0))
    activity_mod._announced_turn_fp.pop(key, None)

    monkeypatch.setattr(activity_mod, "discover_agent_sessions_cached", lambda: [dict(pending)])
    monkeypatch.setattr(activity_mod, "_pane_targets", lambda: {"monitor:6": "monitor:6.0"})
    monkeypatch.setattr(activity_mod, "check_tmux_waiting", lambda *a: None)
    monkeypatch.setattr(activity_mod, "check_tmux_idle", lambda *a: True)
    monkeypatch.setattr(activity_mod, "session_background_activity", lambda *a: {
        "background": 0, "subagents": 0, "compressing": False, "detail": "",
    })
    monkeypatch.setattr(activity_mod.event_bus, "publish", fake_publish)

    ticks = {"n": 0}

    async def fake_sleep(_sec):
        ticks["n"] += 1
        if ticks["n"] > 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(activity_mod.asyncio, "sleep", fake_sleep)
    try:
        asyncio.run(activity_mod._global_activity_monitor())
    except asyncio.CancelledError:
        pass
    assert published == []
    assert global_activity[key] == "idle"


def test_codex_placeholder_has_no_fabricated_last_activity(monkeypatch):
    from moss.agent_bridge import builtin

    monkeypatch.setattr(builtin, "discover_codex_sessions", lambda *a, **k: [])
    monkeypatch.setattr(builtin, "list_tmux_sessions", lambda *a, **k: [])
    monkeypatch.setattr(builtin.discover_codex_sessions, "_unmapped_targets", {"monitor:6": "/w"}, raising=False)
    monkeypatch.setattr(builtin.discover_codex_sessions, "_target_metadata", {}, raising=False)
    pending = builtin.CodexHarness()._session_from_window("monitor:6", "/w")
    assert pending.raw["pendingThread"] is True
    assert pending.last_activity is None


def test_watchdog_skips_pending_threads_and_resolves_stale_events(monkeypatch):
    from moss.services import attention_events as attention
    from moss.services import progress_watchdog as wd
    import moss.services.agent_sessions as agent_sessions
    import moss.session_manager as sm
    import moss.ownership as ownership

    wd._TRACKS.clear()
    resolved = []
    monkeypatch.setattr(attention, "unresolved_events", lambda source: [])
    monkeypatch.setattr(attention, "resolve_events", lambda owner, ids: resolved.append((owner, list(ids))) or len(ids))
    monkeypatch.setattr(attention, "set_item_state", lambda owner, event_id, **kw: resolved.append((owner, [event_id])))
    monkeypatch.setattr(attention, "append_event", lambda **kw: (_ for _ in ()).throw(AssertionError("must not append")))
    monkeypatch.setattr(agent_sessions, "discover_agent_sessions_cached", lambda *a: [{
        "sessionId": "tmux:monitor:6", "harness": "codex", "alive": True,
        "tmuxSession": "monitor:6", "pendingThread": True, "messageCount": 0,
    }])
    monkeypatch.setattr(ownership, "get_session_owner", lambda sid: {"user_id": "user:alice"})
    monkeypatch.setattr(sm, "capture_tmux_session", lambda *a: (_ for _ in ()).throw(AssertionError("must not capture")))
    assert wd.scan_once(now=100) == 0
    assert resolved == []

    # A tracked session that disappears gets its still-open incident resolved.
    wd._TRACKS["codex:gone"] = wd._Track(activity="busy", owner="user:alice", event_ids={"stalled": "attn_old"})
    monkeypatch.setattr(agent_sessions, "discover_agent_sessions_cached", lambda *a: [])
    assert wd.scan_once(now=200) == 0
    assert resolved == [("user:alice", ["attn_old"])]


def test_attention_resolve_session_events_and_owner_scoped_completions(tmp_path, monkeypatch):
    import asyncio
    from moss.api import activity as activity_mod
    from moss.services import attention_events as attention
    from moss.auth import CurrentUser

    monkeypatch.setattr(attention, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    first, _ = attention.append_event(
        owner_id="user:alice", source="idle_cleanup", source_event_id="a1",
        event_type="session.idle_cleanup", reason="waiting_user", evidence_level="observed",
        session_id="s1",
    )
    second, _ = attention.append_event(
        owner_id="user:alice", source="idle_cleanup", source_event_id="a2",
        event_type="session.idle_cleanup", reason="waiting_user", evidence_level="observed",
        session_id="s1",
    )
    other, _ = attention.append_event(
        owner_id="user:alice", source="idle_cleanup", source_event_id="a3",
        event_type="session.idle_cleanup", reason="waiting_user", evidence_level="observed",
        session_id="s2",
    )
    assert attention.resolve_session_events(
        "user:alice", source="idle_cleanup", event_type="session.idle_cleanup", session_id="s1",
    ) == 2
    assert [i["event_id"] for i in attention.list_attention("user:alice")["items"]] == [other["event_id"]]
    assert [r["event_id"] for r in attention.unresolved_events("idle_cleanup")] == [other["event_id"]]

    # Completions endpoint is owner-scoped and exposes server time + identity fields.
    activity_mod.global_activity_completions[:] = [
        {"sessionId": "s1", "localSessionId": "s1", "cwdShort": "a", "timestamp": 50.0,
         "eventId": "e1", "type": "session.completed", "harness": "claude",
         "ownerUserId": "user:alice"},
        {"sessionId": "s2", "localSessionId": "s2", "cwdShort": "b", "timestamp": 51.0,
         "eventId": "e2", "type": "session.completed", "harness": "codex",
         "ownerUserId": "user:bob"},
    ]
    monkeypatch.setattr(activity_mod, "current_user", lambda request: CurrentUser("user:alice", "alice", True))
    response = asyncio.run(activity_mod.get_activity_completions(object(), since=0))
    import json
    assert json.loads(response.body)[0]["eventId"] == "e1"
    assert float(response.headers["X-Server-Time"]) > 0


def test_pane_targets_unifies_pane_id_window_and_bare_session(monkeypatch):
    out = (
        "society\t0.0\t0\t1\t%401\n"
        "society\t2.0\t1\t1\t%403\n"
        "society\t2.1\t1\t0\t%404\n"
    )
    monkeypatch.setattr(activity.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=out))
    t = activity._pane_targets()
    assert t["%403"] == "society:2.0"
    assert t["society:2"] == "society:2.0"
    assert t["society:2.0"] == "society:2.0"
    assert t["society"] == "society:2.0"
    assert t["%401"] == "society:0.0"
    assert t["society:0"] == "society:0.0"


def test_tmux_placeholder_without_rollout_never_announces_on_activity_bump(monkeypatch):
    """A ghost codex tmux:<session> without rollout must never fire completion alerts."""
    import asyncio
    from moss.api import activity as activity_mod
    from moss.core.state import global_activity

    published = []

    async def fake_publish(ev, *, record=True):
        published.append(ev)
        return {**ev, "id": "e1", "timestamp": time.time()}

    tick = {"n": 0}

    def fake_discover():
        tick["n"] += 1
        return [{
            "sessionId": "tmux:society", "localSessionId": "tmux:society",
            "globalSessionId": "local:codex:tmux:society", "harness": "codex",
            "alive": True, "inTmux": "society", "cwdShort": "society",
            "lastActivity": 1797930170 + tick["n"] * 30,
            "messageCount": 0,
        }]

    async def fake_sleep(_s):
        if tick["n"] >= 3:
            raise asyncio.CancelledError()

    monkeypatch.setattr(activity_mod, "discover_agent_sessions_cached", fake_discover)
    monkeypatch.setattr(activity_mod, "_pane_targets", lambda: {"society": "society:0.0"})
    monkeypatch.setattr(activity_mod, "check_tmux_waiting", lambda sid, t: None)
    monkeypatch.setattr(activity_mod, "check_tmux_idle", lambda sid, t: tick["n"] != 2)
    monkeypatch.setattr(activity_mod, "is_tmux_pane_explicitly_busy", lambda t: tick["n"] == 2)
    monkeypatch.setattr(activity_mod, "_codex_turn_state", lambda s, t, **k: None)
    monkeypatch.setattr(activity_mod, "session_background_activity",
                        lambda *a, **k: {"background": 0, "subagents": 0, "compressing": False, "detail": ""})
    monkeypatch.setattr(activity_mod, "_resolve_event_owner", lambda *a: ("u1", "alice"))
    monkeypatch.setattr(activity_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(activity_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(activity_mod, "_project_transition", lambda *a, **k: asyncio.sleep(0))
    global_activity.pop("codex:tmux:society", None)
    activity_mod._observed_turn_stamp.pop("codex:tmux:society", None)

    try:
        asyncio.run(activity_mod._global_activity_monitor())
    except asyncio.CancelledError:
        pass
    assert published == []


def test_list_tmux_sessions_ignores_stale_cc_agent_type_contradicting_live_panes(monkeypatch):
    from moss.sessions import tmux_sessions

    sessions_out = (
        "society\t1794903982\t3\t0\t1797930172\t\tcodex\t\t\t\t\t\t\t\t\n"
    )
    panes_out = (
        "society\tclaude\t/tmp/society\t/dev/pts/1\n"
        "society\tagy\t/tmp/society\t/dev/pts/2\n"
        "society\tsh\t/tmp/society\t/dev/pts/3\n"
    )

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["tmux", "list-sessions"]:
            return SimpleNamespace(returncode=0, stdout=sessions_out)
        if cmd[:2] == ["tmux", "list-panes"]:
            return SimpleNamespace(returncode=0, stdout=panes_out)
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(tmux_sessions.subprocess, "run", fake_run)
    monkeypatch.setattr(tmux_sessions, "_agent_types_by_tty", lambda: {})
    items = tmux_sessions.list_tmux_sessions(force_refresh=True)
    assert len(items) == 1
    assert items[0]["name"] == "society"
    assert items[0]["agentType"] == "claude"
    assert items[0]["hasCodex"] is False
    assert items[0]["hasClaude"] is True


def test_codex_discover_skips_ghost_tmux_session_without_live_codex(monkeypatch):
    from moss.agent_bridge.harnesses import codex as codex_mod

    def fake_discover_codex():
        return []
    fake_discover_codex._unmapped_targets = {}
    fake_discover_codex._target_metadata = {}

    monkeypatch.setattr(codex_mod, "discover_codex_sessions", fake_discover_codex)
    monkeypatch.setattr(codex_mod, "list_tmux_sessions", lambda: [
        {"name": "society", "agentType": "codex", "hasCodex": False, "cwd": "/tmp/society", "activity": 1797930172},
    ])

    sessions = codex_mod.CodexHarness().discover_sessions()
    assert sessions == []


def _run_codex_monitor(monkeypatch, ticks):
    """Drive the global activity monitor over scripted ticks for one real Codex session.

    Each tick is ``(waiting, idle, turn)``. Returns the published events.
    """
    import asyncio
    from moss.api import activity as activity_mod
    from moss.core.state import global_activity

    published = []
    state = {"n": 0}
    key = "codex:real-codex-sid"

    async def fake_publish(ev, *, record=True):
        published.append(ev)
        return {**ev, "id": f"e{len(published)}", "timestamp": time.time()}

    def cur():
        return ticks[min(state["n"] - 1, len(ticks) - 1)]

    def fake_discover():
        state["n"] += 1
        return [{
            "sessionId": "real-codex-sid", "localSessionId": "real-codex-sid",
            "globalSessionId": "local:codex:real-codex-sid", "harness": "codex",
            "alive": True, "inTmux": "personal-code:4", "cwdShort": "personal-code",
            "lastActivity": "2026-12-23T02:00:00Z", "messageCount": 5, "jsonlPath": "/x/rollout.jsonl",
        }]

    async def fake_sleep(_s):
        if state["n"] >= len(ticks):
            raise asyncio.CancelledError()

    monkeypatch.setattr(activity_mod, "discover_agent_sessions_cached", fake_discover)
    monkeypatch.setattr(activity_mod, "_pane_targets", lambda: {"personal-code:4": "personal-code:4.0"})
    monkeypatch.setattr(activity_mod, "check_tmux_waiting", lambda sid, t: cur()[0])
    monkeypatch.setattr(activity_mod, "check_tmux_idle", lambda sid, t: cur()[1])
    monkeypatch.setattr(activity_mod, "is_tmux_pane_explicitly_busy", lambda t: False)
    monkeypatch.setattr(activity_mod, "_codex_turn_state", lambda s, t, **k: cur()[2])
    monkeypatch.setattr(activity_mod, "session_background_activity",
                        lambda *a, **k: {"background": 0, "subagents": 0, "compressing": False, "detail": ""})
    monkeypatch.setattr(activity_mod, "_resolve_event_owner", lambda *a: ("u1", "alice"))
    monkeypatch.setattr(activity_mod, "_tmux_window_name", lambda *a, **k: "log")
    monkeypatch.setattr(activity_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(activity_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(activity_mod, "_project_transition", lambda *a, **k: asyncio.sleep(0))
    for store in (activity_mod._observed_turn_stamp, activity_mod._announced_turns, activity_mod._announced_turn_fp):
        store.clear()
    global_activity.pop(key, None)
    try:
        asyncio.run(activity_mod._global_activity_monitor())
    except asyncio.CancelledError:
        pass
    return published


def _iso(offset_seconds):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(time.time() + offset_seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def test_codex_stale_old_reply_never_announces_when_prompt_is_dismissed(monkeypatch):
    """waiting -> idle with an old finished turn behind it is not a completion."""
    old_done = {"running": False, "reply": "old answer", "completedAt": _iso(-6.7 * 86400),
                "startedAt": _iso(-6.7 * 86400 - 5), "path": "/x/rollout.jsonl"}
    waiting = {"waiting": True, "kind": "permission"}
    events = _run_codex_monitor(monkeypatch, [(waiting, False, old_done), (None, True, old_done), (None, True, old_done)])
    assert [e["type"] for e in events if e["type"] == "session.completed"] == []


def test_codex_stale_turn_is_suppressed_by_freshness_guard_even_if_unseen(monkeypatch):
    """A turn first seen finished days ago at a busy -> idle edge is stale, not news."""
    running = {"running": True, "reply": "", "completedAt": None, "startedAt": _iso(-5), "path": "/x/rollout.jsonl"}
    old_done = {"running": False, "reply": "old answer", "completedAt": _iso(-6.7 * 86400),
                "startedAt": _iso(-6.7 * 86400 - 5), "path": "/x/rollout.jsonl"}
    events = _run_codex_monitor(monkeypatch, [(None, True, running), (None, True, old_done), (None, True, old_done)])
    assert [e for e in events if e["type"] == "session.completed"] == []


def test_codex_fresh_turn_still_announces_with_window_name(monkeypatch):
    running = {"running": True, "reply": "", "completedAt": None, "startedAt": _iso(-30), "path": "/x/rollout.jsonl"}
    done = {"running": False, "reply": "all green", "completedAt": _iso(-1),
            "startedAt": _iso(-30), "path": "/x/rollout.jsonl"}
    events = _run_codex_monitor(monkeypatch, [(None, True, running), (None, True, done), (None, True, done)])
    completed = [e for e in events if e["type"] == "session.completed"]
    assert len(completed) == 1
    assert completed[0]["tmuxWindowName"] == "log"
    assert completed[0]["summary"] == "all green"


def test_alert_title_names_the_tmux_window_when_known():
    import asyncio
    title, _ = asyncio.run(alerts.alert_text({
        "type": "session.completed", "cwdShort": "society", "tmuxWindowName": "llm_query",
        "sessionId": "s1", "summary": "done.", "harness": "claude"}))
    assert title == "society \u00b7 llm_query \u4efb\u52a1\u5b8c\u6210"
    title, _ = asyncio.run(alerts.alert_text({
        "type": "session.waiting", "cwdShort": "society", "tmuxWindowName": "society",
        "waitingLabel": "\u9700\u8981\u4f60\u6388\u6743", "sessionId": "s1", "harness": "claude"}))
    assert title == "society \u9700\u8981\u4f60\u6388\u6743"


def test_tmux_window_name_only_resolves_exact_targets(monkeypatch):
    from moss.services import activity_monitor

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="llm_query\n")

    monkeypatch.setattr(activity_monitor.subprocess, "run", fake_run)
    assert activity_monitor._tmux_window_name("society:3.0") == "llm_query"
    assert calls[-1][-2] == "society:3.0"
    assert activity_monitor._tmux_window_name("society", "%403") == "llm_query"
    assert calls[-1][-2] == "%403"
    calls.clear()
    # A bare session name means "whichever window is active": never guess.
    assert activity_monitor._tmux_window_name("society") == ""
    assert calls == []


def test_agy_idle_prompt_not_stuck_busy_after_thought_for_or_esc_prose(monkeypatch):
    from moss.sessions import pane_state

    finished_with_thought_and_esc = "\n".join([
        "○ Thought for 9.4s (checking footer)",
        "● Edited 1 file (index.html)",
        "  • 修复：兼容 esc to cancel 折行（保留 Claude Enter to confirm · Esc to cancel）。",
        "  需要我帮你 commit 吗?",
        "─" * 80,
        ">",
        "─" * 80,
        "? for shortcuts                                         accept-edits · Gemini Neon · high",
    ])
    actually_running = "\n".join([
        "○ Thought for 9.4s",
        "⣯  Running command...",
        "─" * 80,
        ">",
        "─" * 80,
        "esc to cancel                                           accept-edits · Gemini Neon · high",
    ])

    current_screen = finished_with_thought_and_esc
    monkeypatch.setattr(
        pane_state.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=current_screen),
    )
    assert pane_state.is_tmux_pane_explicitly_busy("%22") is False
    assert pane_state.check_tmux_idle("agy-1", "%22") is True

    current_screen = actually_running
    assert pane_state.is_tmux_pane_explicitly_busy("%22") is True
    assert pane_state.check_tmux_idle("agy-1", "%22") is False


def test_lifecycle_hook_clears_busy_immediately_and_ignores_non_turn_hooks(monkeypatch):
    import asyncio
    from moss.core.state import (
        global_activity,
        global_activity_bg,
        global_activity_started_at,
    )
    from moss.services import completion_notifier, lifecycle_events

    completion_notifier.reset_for_tests()
    monkeypatch.setattr(
        lifecycle_events,
        "tmux_pane_identity",
        lambda pane: {"tmuxSession": "monitor:2.0", "tmuxWindowName": "MOSS", "tmuxPaneId": "%22", "tmuxSessionName": "monitor"} if pane == "%22" else {},
    )
    published = []

    async def fake_publish(event, *, source, turn_key=""):
        published.append((event, source, turn_key))
        return {"id": "e1", "timestamp": 1.0, **event}

    monkeypatch.setattr(lifecycle_events, "publish_completion", fake_publish)

    # Non-turn-end hook must NOT silence polling fallback
    res0 = asyncio.run(lifecycle_events.handle_lifecycle_hook({
        "hook_event_name": "PostToolUse",
        "harness": "agy",
        "session_id": "s-agy-1",
        "tmux_pane": "%22",
    }))
    assert res0["handled"] is False
    assert completion_notifier.hook_capable("agy", "s-agy-1") is False

    # Turn-end Stop hook marks hook_capable AND immediately clears global_activity busy -> idle
    key = "agy:s-agy-1"
    global_activity[key] = "busy"
    global_activity_started_at[key] = "2026-12-28T07:00:00Z"
    global_activity_bg.pop(key, None)
    try:
        res1 = asyncio.run(lifecycle_events.handle_lifecycle_hook({
            "hook_event_name": "Stop",
            "harness": "agy",
            "session_id": "s-agy-1",
            "tmux_pane": "%22",
            "last_assistant_message": "done",
        }))
        assert res1["handled"] is True
        assert completion_notifier.hook_capable("agy", "s-agy-1") is True
        assert global_activity[key] == "idle"
        assert key not in global_activity_started_at
        assert len(published) == 1
    finally:
        global_activity.pop(key, None)
        global_activity_started_at.pop(key, None)


def test_frontend_seen_sync_and_completions_loop_preserves_all_items():
    import pathlib

    html = pathlib.Path("moss/static/index.html").read_text(encoding="utf-8")
    assert "const _selectedLiveSession = computed(" in html
    assert "function displayedAlertSessions()" in html
    assert "if (displayedAlertSessions().some(s => sameSession(sess, s))) return;" in html
    assert "pollGlobalTtsCompletions" not in html
    assert "pushToMsgManager" not in html
