from moss.services import progress_watchdog as wd


def setup_function(_):
    wd._TRACKS.clear()


def test_menu_reported_once_after_threshold_and_rearmed():
    key = "claude:s1"
    assert wd.assess(key, activity="waiting", message_count=3, pane="Do you want to proceed?", history=None, now=0) == []
    opened = wd.assess(key, activity="waiting", message_count=3, pane="Do you want to proceed?", history=None, now=wd.MENU_SECONDS + 1)
    assert [i["kind"] for i in opened] == ["menu"]
    assert wd.assess(key, activity="waiting", message_count=3, pane="x", history=None, now=wd.MENU_SECONDS + 60) == []
    wd.assess(key, activity="busy", message_count=4, pane="y", history=None, now=wd.MENU_SECONDS + 70)
    assert "menu" not in wd._TRACKS[key].reported


def test_stall_ignores_spinner_and_timer_changes():
    key = "claude:s2"
    wd.assess(key, activity="busy", message_count=10, pane="✻ Working… (12s · 1.2k tokens)", history=[], now=0)
    opened = wd.assess(key, activity="busy", message_count=10, pane="✶ Working… (31m · 1.9k tokens)", history=[], now=wd.STALL_SECONDS + 1)
    assert [i["kind"] for i in opened] == ["stalled"]


def test_new_messages_count_as_progress():
    key = "claude:s3"
    wd.assess(key, activity="busy", message_count=10, pane="a", history=[], now=0)
    assert wd.assess(key, activity="busy", message_count=11, pane="a", history=[], now=wd.STALL_SECONDS + 1) == []


def test_pane_error_only_reads_the_last_screen():
    old = "Failed to connect to api.anthropic.com: Status 403\n" + "\n".join(f"line {i}" for i in range(30))
    assert wd.pane_error(old) is None
    reason, line = wd.pane_error("welcome\n Failed to connect to api.anthropic.com: Status 403\n$ ")
    assert "API key" in reason and "403" in line


def test_repeated_identical_tool_calls_flag_a_loop():
    call = {"role": "assistant", "parts": [{"type": "tool_use", "name": "Bash", "inputSummary": '{"command": "ls"}'}]}
    assert wd.repeated_tool_call([call] * wd.LOOP_REPEATS) == "Bash"
    other = {"role": "assistant", "parts": [{"type": "tool_use", "name": "Bash", "inputSummary": '{"command": "pwd"}'}]}
    assert wd.repeated_tool_call([call] * (wd.LOOP_REPEATS - 1) + [other]) == ""


def test_scan_once_records_attention_event(monkeypatch):
    import moss.services.agent_sessions as agent_sessions
    import moss.services.attention_events as attention
    import moss.session_manager as sm
    import moss.ownership as ownership
    from moss.core import state

    monkeypatch.setattr(ownership, "get_session_owner", lambda sid: {"user_id": "user:alice"})
    monkeypatch.setattr(ownership, "get_tmux_owner", lambda name: None)
    session = {"sessionId": "s9", "harness": "claude", "alive": True,
               "tmuxSession": "pane9:0.0", "messageCount": 1, "title": "demo"}
    monkeypatch.setattr(agent_sessions, "discover_agent_sessions_cached", lambda *a: [session])
    monkeypatch.setattr(sm, "capture_tmux_session", lambda *a: {"success": True, "content": "Invalid API key · Please run /login"})
    recorded = []
    monkeypatch.setattr(attention, "append_event", lambda **kw: recorded.append(kw) or ({}, True))
    state.global_activity["claude:s9"] = "idle"
    assert wd.scan_once(now=100) == 0  # inside the error grace period
    assert wd.scan_once(now=100 + wd.ERROR_GRACE_SECONDS) == 1
    assert recorded[0]["event_type"] == "watchdog.error" and recorded[0]["owner_id"] == "user:alice"
    assert wd.scan_once(now=160 + wd.ERROR_GRACE_SECONDS) == 0  # same incident is not re-reported


def test_owner_inferred_from_workspace_path():
    assert wd._owner_from_cwd("/workspace/alice/project/x") == "user:alice"
    assert wd._owner_from_cwd("/tmp/scratch") == ""


def test_error_waits_for_grace_period_and_blips_stay_quiet():
    key = "claude:g1"
    bad = "welcome\n Invalid API key · Please run /login\n$ "
    assert wd.assess(key, activity="idle", message_count=1, pane=bad, history=None, now=0) == []
    # The agent got past it before the grace period: nothing is reported.
    assert wd.assess(key, activity="idle", message_count=2, pane="all good\n$ ", history=None, now=60) == []
    assert wd.assess(key, activity="idle", message_count=2, pane=bad, history=None, now=120) == []
    opened = wd.assess(key, activity="idle", message_count=2, pane=bad, history=None, now=120 + wd.ERROR_GRACE_SECONDS)
    assert [i["kind"] for i in opened] == ["error"]


def test_gateway_error_moss_retries_is_not_reported_until_recovery_gives_up():
    key = "claude:g2"
    pane = "● Please run /login · API Error: 403 Upstream request failed (HTTP 403)\n❯ \n"
    late = wd.ERROR_GRACE_SECONDS + 10
    assert wd.assess(key, activity="idle", message_count=1, pane=pane, history=None, now=0, recovering=True) == []
    assert wd.assess(key, activity="idle", message_count=1, pane=pane, history=None, now=late, recovering=True) == []
    wd.assess(key, activity="idle", message_count=1, pane=pane, history=None, now=late + 1, recovering=False)
    opened = wd.assess(key, activity="idle", message_count=1, pane=pane, history=None, now=2 * late + 2, recovering=False)
    assert [i["kind"] for i in opened] == ["error"]


def test_same_command_once_per_prompt_is_not_a_loop():
    call = {"role": "assistant", "parts": [{"type": "tool_use", "name": "Bash", "inputSummary": '{"command": "check"}'}]}
    prompt = {"role": "user", "content": "Check progress"}
    assert wd.repeated_tool_call([prompt, call] * (wd.LOOP_REPEATS + 2)) == ""


def test_cleared_incident_is_queued_for_auto_resolve():
    key = "claude:g3"
    wd._TRACKS.clear()
    wd.assess(key, activity="waiting", message_count=1, pane="menu", history=None, now=0)
    wd.assess(key, activity="waiting", message_count=1, pane="menu", history=None, now=wd.MENU_SECONDS + 1)
    wd._TRACKS[key].event_ids["menu"] = "attn_x"
    wd.assess(key, activity="busy", message_count=2, pane="working", history=None, now=wd.MENU_SECONDS + 30)
    assert wd._TRACKS[key].cleared == ["attn_x"]
