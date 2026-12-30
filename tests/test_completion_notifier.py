"""Hook-driven completion notifications: dedupe, fallback, identity.

Pins the design in services/completion_notifier.py: the lifecycle ``Stop`` hook is
authoritative; screen-scraping only covers sessions that do not report hooks.
"""

import asyncio
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from moss.services import completion_notifier as notifier
from moss.services import lifecycle_events

ROOT = Path(__file__).resolve().parents[1]
SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def bus(monkeypatch):
    published = []

    async def fake_publish(event, *, record=True):
        published.append(event)
        return {**event, "id": f"e{len(published)}", "timestamp": time.time()}

    monkeypatch.setattr(notifier.event_bus, "publish", fake_publish)
    from moss.core.state import global_activity_completions
    global_activity_completions.clear()
    return published


@pytest.fixture
def pane(monkeypatch):
    monkeypatch.setattr(lifecycle_events, "tmux_pane_identity", lambda pane_id: {
        "tmuxSession": "society:3.0", "tmuxWindowName": "llm_query",
        "tmuxPaneId": pane_id, "tmuxSessionName": "society",
    })


def _stop(**extra):
    payload = {
        "hook_event_name": "Stop", "session_id": SID, "cwd": "/work/society",
        "harness": "claude", "tmux_pane": "%404", "last_assistant_message": "all green",
        "transcript_path": "/t/x.jsonl", "owner_user_id": "user:alice", "owner_username": "alice",
    }
    payload.update(extra)
    return payload


def _poll_event(sid=SID, harness="claude"):
    return {"type": "session.completed", "sessionId": sid, "localSessionId": sid,
            "harness": harness, "cwdShort": "society", "tmuxSession": "society:3.0",
            "tmuxWindowName": "llm_query"}


def test_stop_hook_publishes_one_completion_that_names_the_window(bus, pane):
    result = asyncio.run(lifecycle_events.handle_lifecycle_hook(_stop()))
    assert result["published"] is True
    assert len(bus) == 1
    event = bus[0]
    assert event["type"] == "session.completed"
    assert event["sessionId"] == SID and event["harness"] == "claude"
    assert event["tmuxWindowName"] == "llm_query" and event["tmuxSession"] == "society:3.0"
    assert event["ownerUserId"] == "user:alice" and event["summary"] == "all green"


def test_same_turn_delivered_twice_is_announced_once(bus, pane):
    asyncio.run(lifecycle_events.handle_lifecycle_hook(_stop()))
    again = asyncio.run(lifecycle_events.handle_lifecycle_hook(_stop()))
    assert again["published"] is False
    assert len(bus) == 1


def test_codex_turn_id_is_the_idempotency_key(bus, pane):
    for turn, expected in (("t1", 1), ("t1", 1), ("t2", 2)):
        asyncio.run(lifecycle_events.handle_lifecycle_hook(
            _stop(harness="codex", turn_id=turn, last_assistant_message="same text")))
        assert len(bus) == expected


def test_poller_stands_down_only_after_turn_end_hook(bus, pane):
    # Non-turn-end hooks (UserPromptSubmit) must NOT silence polling fallback.
    asyncio.run(lifecycle_events.handle_lifecycle_hook(
        {"hook_event_name": "UserPromptSubmit", "session_id": SID, "harness": "claude", "tmux_pane": "%404"}))
    assert bus == []
    assert not notifier.hook_capable("claude", SID)
    # Once a verified turn-end Stop hook lands with a valid pane, polling stands down.
    asyncio.run(lifecycle_events.handle_lifecycle_hook(_stop()))
    assert len(bus) == 1
    assert notifier.hook_capable("claude", SID)
    assert asyncio.run(notifier.publish_completion(_poll_event(), source=notifier.SOURCE_POLL)) is None
    assert len(bus) == 1


def test_poller_still_covers_sessions_without_hooks(bus):
    published = asyncio.run(notifier.publish_completion(_poll_event(), source=notifier.SOURCE_POLL))
    assert published is not None and len(bus) == 1


def test_hook_and_poll_for_one_finish_collapse_into_one(bus, pane):
    # Poller saw the edge first (session not yet known to have hooks) ...
    asyncio.run(notifier.publish_completion(_poll_event(), source=notifier.SOURCE_POLL))
    # ... the hook for the very same finish lands moments later.
    late = asyncio.run(lifecycle_events.handle_lifecycle_hook(_stop()))
    assert late["published"] is False
    assert len(bus) == 1


def test_hook_state_survives_a_restart(bus, pane):
    asyncio.run(lifecycle_events.handle_lifecycle_hook(_stop(turn_id="t1")))
    assert notifier.hook_capable("claude", SID)
    notifier._hook_seen.clear()
    notifier._loaded = False
    assert notifier.hook_capable("claude", SID)  # reloaded from MOSS_HOME


def test_hook_without_tmux_pane_or_session_is_ignored(bus, monkeypatch):
    monkeypatch.setattr(lifecycle_events, "tmux_pane_identity", lambda p: {})
    result = asyncio.run(lifecycle_events.handle_lifecycle_hook(_stop(tmux_pane="")))
    assert result["handled"] is False and bus == []
    assert asyncio.run(lifecycle_events.handle_lifecycle_hook({"hook_event_name": "Stop"}))["ok"] is False


def test_stop_hook_active_continuation_is_not_a_new_turn(bus, pane):
    result = asyncio.run(lifecycle_events.handle_lifecycle_hook(_stop(stop_hook_active=True)))
    assert result["handled"] is False and bus == []


def test_tmux_pane_identity_resolves_window_name(monkeypatch):
    def fake_run(cmd, **kwargs):
        assert cmd[:5] == ["tmux", "display-message", "-p", "-t", "%404"]
        return SimpleNamespace(returncode=0, stdout="society\t3\t0\tllm_query\t%404\n")

    monkeypatch.setattr(lifecycle_events.subprocess, "run", fake_run)
    assert lifecycle_events.tmux_pane_identity("%404") == {
        "tmuxSession": "society:3.0", "tmuxWindowName": "llm_query",
        "tmuxPaneId": "%404", "tmuxSessionName": "society"}
    assert lifecycle_events.tmux_pane_identity("society:3") == {}  # only exact %pane ids


def test_lifecycle_endpoint_is_loopback_only(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from moss.api import hooks

    app = FastAPI()
    app.include_router(hooks.router)
    # The suite's test client is not loopback, which is exactly the case to refuse.
    response = TestClient(app).post("/api/hooks/lifecycle", json=_stop())
    assert response.status_code == 403


def test_hook_script_posts_payload_with_pane_and_owner(tmp_path):
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received["path"] = self.path
            received["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = {**os.environ, "MOSS_HOOK_SYNC": "1", "TMUX_PANE": "%404", "CC_AGENT_TYPE": "codex",
               "CC_OWNER_USER_ID": "user:alice", "CC_OWNER_USERNAME": "alice",
               "MOSS_URL": f"http://10.0.0.9:{server.server_port}"}
        result = subprocess.run(
            ["bash", str(ROOT / "scripts" / "hooks" / "moss_lifecycle_event.sh"), "Stop"],
            input=json.dumps({"session_id": SID, "last_assistant_message": "hi"}),
            capture_output=True, text=True, env=env, timeout=15)
    finally:
        server.shutdown()
    assert result.returncode == 0 and result.stdout == "" and result.stderr == ""
    assert received["path"] == "/api/hooks/lifecycle"
    body = received["body"]
    assert body["hook_event_name"] == "Stop" and body["session_id"] == SID
    assert body["harness"] == "codex" and body["tmux_pane"] == "%404"
    assert body["owner_user_id"] == "user:alice"


def test_hook_script_is_silent_and_fail_open_without_a_pane_or_server():
    env = {k: v for k, v in os.environ.items() if k != "TMUX_PANE"}
    quiet = subprocess.run(["bash", str(ROOT / "scripts" / "hooks" / "moss_lifecycle_event.sh"), "Stop"],
                           input="{}", capture_output=True, text=True, env=env, timeout=10)
    assert quiet.returncode == 0 and quiet.stdout == "" and quiet.stderr == ""
    env.update({"TMUX_PANE": "%1", "MOSS_URL": "http://127.0.0.1:9", "MOSS_HOOK_SYNC": "1"})
    down = subprocess.run(["bash", str(ROOT / "scripts" / "hooks" / "moss_lifecycle_event.sh"), "Stop"],
                          input="{}", capture_output=True, text=True, env=env, timeout=10)
    assert down.returncode == 0 and down.stdout == ""


def test_claude_and_codex_configs_register_the_lifecycle_hook(tmp_path, monkeypatch):
    from moss import agent_secrets

    claude = agent_secrets._claude_moss_hooks()
    assert "moss_lifecycle_event.sh" in claude["Stop"][0]["hooks"][0]["command"]
    # The harness is passed explicitly: $CC_AGENT_TYPE can be stale for a window.
    assert claude["Stop"][0]["hooks"][0]["command"].endswith(" Stop claude")
    assert claude["UserPromptSubmit"][0]["hooks"][0]["command"].endswith(" UserPromptSubmit claude")


# --------------------------------------------------------------------------- #
# agy: Antigravity's own Stop hook (camelCase payload, no reply text, strict JSON out)
# --------------------------------------------------------------------------- #

def _agy_stop(**extra):
    payload = {
        "hookEventName": "Stop", "conversationId": SID, "cwd": "/work/society",
        "workspacePaths": ["/work/society"], "terminationReason": "NO_TOOL_CALL",
        "continuationActive": False, "fullyIdle": True, "harness": "agy", "tmux_pane": "%403",
        "transcriptPath": "/t/transcript.jsonl", "owner_user_id": "user:alice",
    }
    payload.update(extra)
    return payload


def test_agy_stop_payload_is_normalised(bus, pane):
    result = asyncio.run(lifecycle_events.handle_lifecycle_hook(_agy_stop()))
    assert result["published"] is True
    event = bus[0]
    assert event["harness"] == "agy" and event["sessionId"] == SID
    assert event["globalSessionId"] == f"local:agy:{SID}"
    assert event["cwdShort"] == "society" and event["tmuxWindowName"] == "llm_query"


@pytest.mark.parametrize("extra", [{"terminationReason": "USER_CANCELED"}, {"continuationActive": True}])
def test_agy_aborted_or_continued_turn_is_not_a_completion(bus, pane, extra):
    result = asyncio.run(lifecycle_events.handle_lifecycle_hook(_agy_stop(**extra)))
    assert result["handled"] is False and bus == []


def test_agy_session_start_does_not_silence_polling_until_stop(bus, pane):
    asyncio.run(lifecycle_events.handle_lifecycle_hook(
        {"hookEventName": "SessionStart", "conversationId": SID, "harness": "agy", "tmux_pane": "%403"}))
    assert not notifier.hook_capable("agy", SID) and bus == []
    asyncio.run(lifecycle_events.handle_lifecycle_hook(_agy_stop()))
    assert notifier.hook_capable("agy", SID) and len(bus) == 1


def test_hook_script_answers_agy_with_a_valid_noop_object():
    base = {k: v for k, v in os.environ.items() if k not in {"TMUX_PANE", "CC_AGENT_TYPE"}}
    script = str(ROOT / "scripts" / "hooks" / "moss_lifecycle_event.sh")
    for env_extra in ({}, {"TMUX_PANE": "%1", "MOSS_URL": "http://127.0.0.1:9", "MOSS_HOOK_SYNC": "1"}):
        agy = subprocess.run(["bash", script, "Stop", "agy"], input="{}", capture_output=True, text=True,
                             env={**base, **env_extra}, timeout=10)
        assert agy.returncode == 0 and json.loads(agy.stdout) == {} and agy.stderr == ""
        claude = subprocess.run(["bash", script, "Stop", "claude"], input="{}", capture_output=True, text=True,
                                env={**base, **env_extra}, timeout=10)
        assert claude.returncode == 0 and claude.stdout == "" and claude.stderr == ""


def test_hook_script_trusts_the_registered_harness_over_a_stale_tmux_variable():
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "MOSS_HOOK_SYNC": "1", "TMUX_PANE": "%9", "CC_AGENT_TYPE": "codex",  # stale session var
               "MOSS_URL": f"http://10.0.0.9:{server.server_port}"}
        subprocess.run(["bash", str(ROOT / "scripts" / "hooks" / "moss_lifecycle_event.sh"), "Stop", "agy"],
                       input=json.dumps({"hookEventName": "Stop", "conversationId": SID}),
                       capture_output=True, text=True, env=env, timeout=15)
    finally:
        server.shutdown()
    assert received["body"]["harness"] == "agy" and received["body"]["hook_event_name"] == "Stop"


def test_agy_hooks_json_is_owner_scoped_and_keeps_other_groups(tmp_path):
    from moss import agent_secrets

    path = tmp_path / ".gemini" / "config" / "hooks.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"rm-guard": {"PreToolUse": [{"matcher": "*", "hooks": [{"command": "x"}]}]}}))
    for _ in range(2):  # idempotent
        agent_secrets._render_agy_lifecycle_hooks(str(tmp_path))
    data = json.loads(path.read_text())
    assert "rm-guard" in data  # the user's own group is untouched
    group = data["moss-lifecycle"]
    assert group["Stop"][0]["command"].endswith("moss_lifecycle_event.sh Stop agy")
    assert group["SessionStart"][0]["command"].endswith("moss_lifecycle_event.sh SessionStart agy")
    assert "matcher" not in group["Stop"][0]  # agy's Stop takes a flat handler list


# --------------------------------------------------------------------------- #
# Every harness through the one pipeline: same guarantees, whatever the CLI.
# --------------------------------------------------------------------------- #

HARNESSES = ["claude", "codex", "agy", "hermes", "dell-pi"]


def _iso(offset_seconds):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(time.time() + offset_seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def _drive_poller(monkeypatch, harness, ticks, hook_capable=False):
    """Run the screen-polling monitor over scripted ticks for one session of ``harness``.

    A tick is ``(waiting, idle, reply_age_seconds)``; ``reply_age_seconds`` is how old
    the session's final assistant reply is. Returns the published events.
    """
    from moss.api import activity as activity_mod
    from moss.core.state import global_activity

    published = []
    state = {"n": 0}
    sid = f"{harness}-session-0001"
    key = f"{harness}:{sid}"

    async def fake_publish(event, *, record=True):
        published.append(event)
        return {**event, "id": f"e{len(published)}", "timestamp": time.time()}

    def cur():
        return ticks[min(state["n"] - 1, len(ticks) - 1)]

    def fake_discover():
        state["n"] += 1
        session = {
            "sessionId": sid, "localSessionId": sid, "globalSessionId": f"local:{harness}:{sid}",
            "harness": harness, "alive": True, "inTmux": "proj:2", "tmuxPaneId": "%77",
            "cwdShort": "proj", "messageCount": 4, "lastActivity": _iso(-cur()[2]),
            "agentState": "idle" if cur()[1] else "working", "jsonlPath": "/x/rollout.jsonl",
            "ownerUserId": "u1", "ownerUsername": "alice",
        }
        return [session]

    def history(_sid, _limit, _offset, _harness):
        waiting, idle, reply_age = cur()
        return {"success": True, "messages": [
            {"role": "user", "content": "question", "timestamp": _iso(-reply_age - 5)},
            {"role": "assistant", "content": f"answer from {harness}", "uuid": f"reply-{int(reply_age // 1000)}-{reply_age < 1000}",
             "timestamp": _iso(-reply_age)},
        ]}

    def codex_turn(s, t, **k):
        waiting, idle, reply_age = cur()
        if idle is False and waiting is None:
            return {"running": True, "reply": "", "completedAt": None, "startedAt": _iso(-5), "path": "/x/r.jsonl"}
        return {"running": False, "reply": f"answer from {harness}", "completedAt": _iso(-reply_age),
                "startedAt": _iso(-reply_age - 5), "path": "/x/r.jsonl"}

    async def fake_sleep(_s):
        if state["n"] >= len(ticks):
            raise asyncio.CancelledError()

    monkeypatch.setattr(activity_mod, "discover_agent_sessions_cached", fake_discover)
    monkeypatch.setattr(activity_mod, "_pane_targets", lambda: {"proj:2": "proj:2.0", "%77": "proj:2.0"})
    monkeypatch.setattr(activity_mod, "check_tmux_waiting", lambda s, t: cur()[0])
    monkeypatch.setattr(activity_mod, "check_tmux_idle", lambda s, t: cur()[1])
    monkeypatch.setattr(activity_mod, "is_tmux_pane_explicitly_busy", lambda t: not cur()[1])
    monkeypatch.setattr(activity_mod, "get_agent_history", history)
    monkeypatch.setattr(activity_mod, "_codex_turn_state", codex_turn)
    monkeypatch.setattr(activity_mod, "session_background_activity",
                        lambda *a, **k: {"background": 0, "subagents": 0, "compressing": False, "detail": ""})
    monkeypatch.setattr(activity_mod, "_tmux_window_name", lambda *a, **k: "build")
    monkeypatch.setattr(activity_mod, "_project_transition", lambda *a, **k: asyncio.sleep(0))
    monkeypatch.setattr(notifier.event_bus, "publish", fake_publish)
    monkeypatch.setattr(activity_mod.event_bus, "publish", fake_publish)
    monkeypatch.setattr(activity_mod.asyncio, "sleep", fake_sleep)
    for store in (activity_mod._observed_turn_stamp, activity_mod._announced_turns, activity_mod._announced_turn_fp):
        store.clear()
    global_activity.pop(key, None)
    if hook_capable:
        notifier.note_hook_seen(harness, sid)
    try:
        asyncio.run(activity_mod._global_activity_monitor())
    except asyncio.CancelledError:
        pass
    return [e for e in published if e["type"] == "session.completed"]


WAITING = {"waiting": True, "kind": "permission"}


@pytest.mark.parametrize("harness", HARNESSES)
def test_every_harness_dismissed_prompt_over_an_old_reply_is_not_a_completion(monkeypatch, harness):
    old = 6.7 * 86400
    ticks = [(WAITING, False, old), (None, True, old), (None, True, old), (None, True, old)]
    assert _drive_poller(monkeypatch, harness, ticks) == []


@pytest.mark.parametrize("harness", HARNESSES)
def test_every_harness_quiet_idle_session_never_announces(monkeypatch, harness):
    ticks = [(None, True, 7200)] * 5
    assert _drive_poller(monkeypatch, harness, ticks) == []


@pytest.mark.parametrize("harness", HARNESSES)
def test_every_harness_a_fresh_finished_turn_announces_once_with_its_window(monkeypatch, harness):
    ticks = [(None, True, 7200), (None, False, 7200), (None, False, 7200), (None, True, 1), (None, True, 1), (None, True, 1)]
    events = _drive_poller(monkeypatch, harness, ticks)
    assert len(events) == 1, events
    assert events[0]["harness"] == harness and events[0]["tmuxWindowName"] == "build"


@pytest.mark.parametrize("harness", HARNESSES)
def test_every_harness_hook_driven_session_is_never_announced_by_polling(monkeypatch, harness):
    ticks = [(None, True, 7200), (None, False, 7200), (None, False, 7200), (None, True, 1), (None, True, 1)]
    assert _drive_poller(monkeypatch, harness, ticks, hook_capable=True) == []


def test_pane_without_a_session_id_needs_a_sustained_busy_period(monkeypatch):
    """A resize/redraw can blink a pane busy for one tick; that is not a finished turn."""
    from moss.api import activity as activity_mod

    def run(busy_ticks):
        published = []
        state = {"n": 0}

        async def fake_publish(event, *, record=True):
            published.append(event)
            return {**event, "id": "e1", "timestamp": time.time()}

        script = [True] * 2 + [False] * busy_ticks + [True] * 3

        def fake_discover():
            state["n"] += 1
            return [{"sessionId": "tmux:proj:2", "localSessionId": "tmux:proj:2", "harness": "pi", "alive": True,
                     "inTmux": "proj:2", "cwdShort": "proj", "messageCount": 0, "ownerUserId": "u1"}]

        async def fake_sleep(_s):
            if state["n"] >= len(script):
                raise asyncio.CancelledError()

        clock = {"t": 1_800_000_000.0}
        monkeypatch.setattr(activity_mod.time, "time", lambda: clock["t"])

        from datetime import datetime as real_datetime

        class FakeDatetime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return real_datetime.fromtimestamp(clock["t"], tz)

        # "busy since" is stamped with datetime.now(); keep both on the scripted clock.
        monkeypatch.setattr(activity_mod, "datetime", FakeDatetime)
        monkeypatch.setattr(activity_mod, "discover_agent_sessions_cached",
                            lambda: (clock.__setitem__("t", clock["t"] + 3.0), fake_discover())[1])
        monkeypatch.setattr(activity_mod, "_pane_targets", lambda: {"proj:2": "proj:2.0"})
        monkeypatch.setattr(activity_mod, "check_tmux_waiting", lambda s, t: None)
        monkeypatch.setattr(activity_mod, "check_tmux_idle", lambda s, t: script[min(state["n"] - 1, len(script) - 1)])
        monkeypatch.setattr(activity_mod, "is_tmux_pane_explicitly_busy", lambda t: False)
        monkeypatch.setattr(activity_mod, "session_background_activity",
                            lambda *a, **k: {"background": 0, "subagents": 0, "compressing": False, "detail": ""})
        monkeypatch.setattr(activity_mod, "_tmux_window_name", lambda *a, **k: "w")
        monkeypatch.setattr(activity_mod, "_project_transition", lambda *a, **k: asyncio.sleep(0))
        monkeypatch.setattr(activity_mod, "_resolve_event_owner", lambda *a: ("u1", "alice"))
        monkeypatch.setattr(notifier.event_bus, "publish", fake_publish)
        monkeypatch.setattr(activity_mod.asyncio, "sleep", fake_sleep)
        activity_mod.global_activity.pop("pi:tmux:proj:2", None)
        activity_mod.global_activity_started_at.pop("pi:tmux:proj:2", None)
        notifier.reset_for_tests()
        try:
            asyncio.run(activity_mod._global_activity_monitor())
        except asyncio.CancelledError:
            pass
        return [e for e in published if e["type"] == "session.completed"]

    assert run(busy_ticks=1) == []      # one-tick blink
    assert len(run(busy_ticks=4)) == 1  # a real, sustained turn
