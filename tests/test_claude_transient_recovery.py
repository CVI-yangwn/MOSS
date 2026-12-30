"""Claude Code half of the transient-error recovery.

The Codex behaviour is covered by test_codex_recovery.py; these tests pin the
Claude pane parsing (the gateway's 503/quota shape that ends a turn) and the
shared bounded state machine when it is driven by Claude panes.
"""

from moss.services.codex_recovery import (
    TransientRecoveryManager,
    observe_claude_pane,
)

# The exact failure that motivated this: ebill ran out of SK balance and every
# Claude turn ended with this line, leaving the pane at an empty prompt.
QUOTA_503 = (
    'Error: 503: {"type":"insufficient_quota","message":"No upstream available: '
    'no SK with positive balance","code":"service_unavailable"}'
)


def _pane(error_line: str = QUOTA_503, prompt: str = "") -> str:
    """A dead turn as Claude Code renders it: error, then only the input box."""
    border = "─" * 60
    return (
        f"● Read(file)\n\n{error_line}\n\n"
        f"                     new task? /clear to save 100k tokens\n"
        f"{border}\n❯ {prompt}\n{border}\n"
        f"  ⏵⏵ don't ask on (shift+tab to cycle) · → for agents\n"
    )


def test_observe_claude_pane_recognizes_quota_503():
    observed = observe_claude_pane(_pane())

    assert observed.transient_error is True
    assert observed.error_type == "quota"
    assert observed.transient_key == "503:insufficient_quota"
    assert observed.idle is True


def test_observe_claude_pane_recognizes_rate_limit_and_overload():
    rate = observe_claude_pane(
        'API Error: 429 {"type":"rate_limit_error","message":"Rate limit reached"}'
    )
    assert (rate.transient_error, rate.error_type) == (True, "rate_limit")

    overloaded = observe_claude_pane(
        'API Error: 529 {"type":"overloaded_error","message":"Overloaded"}'
    )
    assert (overloaded.transient_error, overloaded.error_type) == (True, "overloaded")


def test_observe_claude_pane_ignores_client_errors():
    # Auth/config problems are not worth a retry: the budget would just burn.
    for line in (
        'Error: 401: {"type":"authentication_error","message":"invalid key"}',
        'Error: 400: {"type":"invalid_request_error","message":"prompt too long"}',
        'Error: 404: {"type":"not_found_error","message":"model not found"}',
    ):
        observed = observe_claude_pane(_pane(line))
        assert observed.transient_error is False, line


def test_observe_claude_pane_ignores_error_followed_by_more_work():
    """A session that prints this error while debugging it is not a dead turn.

    This guard was written while its own author's pane was full of exactly this
    text; without this check it would auto-continue that session forever.
    """
    observed = observe_claude_pane(
        f"{QUOTA_503}\n\n● Bash(pytest -q)\n  poll -> retrying\n\n❯ \n"
    )
    assert observed.transient_error is False


def test_observe_claude_pane_ignores_error_in_the_middle_of_a_turn():
    observed = observe_claude_pane(
        f"● Read(file)\n\n{QUOTA_503}\n\n● Edit(guard.py)\n  updated\n\n❯ \n"
    )
    assert observed.transient_error is False


def test_observe_claude_pane_is_not_idle_while_streaming():
    # `esc to interrupt` after the failure means the CLI is already retrying or
    # the next turn is running - sending "继续" here would double up.
    observed = observe_claude_pane(
        f"{QUOTA_503}\n\n✻ Retrying… (esc to interrupt)\n\n❯ \n"
    )
    assert observed.transient_error is True
    assert observed.idle is False


def test_observe_claude_pane_handles_a_wrapped_error_line():
    """The real pane wraps this JSON across lines; the wrap is part of the error."""
    border = "─" * 80
    # 80 columns: the error line fills the width and continues on the next line.
    first = QUOTA_503[:80]
    rest = QUOTA_503[80:]
    pane = (
        f"● Read(guard.py)\n\n{first}\n{rest}\n\n"
        f"{border}\n❯ \n{border}\n"
        f"  ⏵⏵ don't ask on (shift+tab to cycle) · → for agents\n"
    )
    observed = observe_claude_pane(pane)
    assert observed.transient_error is True
    assert observed.transient_key == "503:insufficient_quota"
    assert observed.idle is True


def test_observe_claude_pane_reports_idle_without_errors():
    observed = observe_claude_pane("● Done.\n\n❯ \n")
    assert observed.transient_error is False
    assert observed.idle is True


def test_claude_manager_sends_continue_once_then_recovers():
    panes = {"moss": _pane()}
    sent: list[tuple[str, str]] = []
    clock = {"now": 1000.0}
    manager = TransientRecoveryManager(
        harness="claude",
        env_prefix="MOSS_TEST_CLAUDE",
        observe_fn=observe_claude_pane,
        capture_fn=lambda name: panes[name],
        send_fn=lambda name, message: sent.append((name, message)) or {"success": True},
        now_fn=lambda: clock["now"],
        enabled=True,
        delays=(0.0,),
        outcome_timeout=10.0,
    )

    first = manager.poll_session("moss")
    assert first["sentNow"] is True
    assert sent == [("moss", "继续")]
    assert first["status"] == "retrying"

    # Same error still on screen right after the send: hold, do not spam.
    clock["now"] += 1.0
    holding = manager.poll_session("moss")
    assert holding["sentNow"] is False
    assert len(sent) == 1

    # A healthy prompt with no error clears the recovery state.
    panes["moss"] = "● Resumed.\n\n❯ \n"
    clock["now"] += 15.0
    recovered = manager.poll_session("moss")
    assert recovered["status"] == "recovered"
    assert recovered["attempts"] == 0


def test_claude_manager_stops_after_the_attempt_budget():
    panes = {"moss": _pane()}
    sent: list[str] = []
    clock = {"now": 0.0}
    manager = TransientRecoveryManager(
        harness="claude",
        env_prefix="MOSS_TEST_CLAUDE",
        observe_fn=observe_claude_pane,
        capture_fn=lambda name: panes[name],
        send_fn=lambda name, message: sent.append(name) or {"success": True},
        now_fn=lambda: clock["now"],
        enabled=True,
        delays=(0.0,),
        outcome_timeout=1.0,
        max_attempts=20,
        slow_interval=600.0,
        slow_max_attempts=2,
    )

    for _ in range(60):
        clock["now"] += 5.0
        manager.poll_session("moss")
    # Fast phase spent; the slow phase waits for its interval.
    assert len(sent) == 20
    assert manager.poll_session("moss")["status"] == "backoff"

    for _ in range(300):
        clock["now"] += 5.0
        manager.poll_session("moss")
    # Two slow retries ten minutes apart, then a hard stop.
    assert len(sent) == 22
    assert manager.poll_session("moss")["status"] == "exhausted"


GATEWAY_403 = (
    "● Please run /login · API Error: 403 Upstream request failed (HTTP 403); the\n"
    "  attempt budget has ended. (request id: 2026110110310842336568367691389)\n"
    "  (request id: 2026110110310842336568367691389)"
)


def test_gateway_403_wrapped_by_claude_is_a_dead_turn():
    # The 11/01 outage: ebill's upstream 403 wraps onto indented lines and the
    # turn footer follows. It must count as a dead turn, not as a config error.
    pane = _pane(GATEWAY_403 + "\n✻ Cooked for 3s · done 10:31 AM")
    observed = observe_claude_pane(pane)
    assert observed.transient_error and observed.idle and not observed.goal_cleared


def test_cleared_goal_is_restored_instead_of_plain_continue():
    goal_notice = ('● Goal cleared after an unrecoverable error (authentication failed): "做游戏…". Run\n'
                   "  /goal again to continue.")
    panes = {"gh": _pane(GATEWAY_403 + "\n" + goal_notice)}
    sent: list[str] = []
    manager = TransientRecoveryManager(
        harness="claude",
        env_prefix="MOSS_TEST_CLAUDE",
        observe_fn=observe_claude_pane,
        capture_fn=lambda name: panes[name],
        send_fn=lambda name, message: sent.append(message) or {"success": True},
        enabled=True,
        delays=(0.0,),
        goal_fn=lambda name: "把西游游戏做出来",
    )
    assert observe_claude_pane(panes["gh"]).goal_cleared
    assert manager.poll_session("gh")["sentNow"] is True
    assert sent == ["/goal 把西游游戏做出来"]


def test_real_auth_failure_is_still_not_retried():
    for line in ('API Error: 401 {"type":"authentication_error","message":"API key has been revoked"}',
                 'API Error: 403 {"type":"permission_error","message":"forbidden"}'):
        assert observe_claude_pane(_pane(line)).transient_error is False


def test_claude_manager_ignores_unrelated_sessions():
    # poll_all must only touch the harness it was built for.
    manager = TransientRecoveryManager(
        harness="claude",
        env_prefix="MOSS_TEST_CLAUDE",
        observe_fn=observe_claude_pane,
        enabled=True,
    )
    assert manager.harness == "claude"
    assert manager.env_prefix == "MOSS_TEST_CLAUDE"


def test_pane_target_and_session_name_share_recovery_state():
    """get_status passes a pane target; poll_all passes a session name."""
    panes = {"rsi-label": _pane()}
    sent: list[str] = []
    manager = TransientRecoveryManager(
        harness="claude",
        env_prefix="MOSS_TEST_CLAUDE",
        observe_fn=observe_claude_pane,
        capture_fn=lambda name: panes[name],
        send_fn=lambda name, message: sent.append(name) or {"success": True},
        enabled=True,
        delays=(0.0,),
    )

    assert manager.poll_session("rsi-label")["sentNow"] is True
    # Same session addressed as a pane target must read the same slot, not a
    # fresh "normal" one.
    target = manager.status_for("rsi-label:0.0")
    assert target["status"] == "retrying"
    assert target["attempts"] == 1


def test_report_quoting_the_403_is_not_a_dead_turn():
    # An agent summarising the outage keeps writing after the quoted error.
    report = ("● 巡检结果：\n"
              "  - 08:31 报错 API Error: 403 Upstream request failed (HTTP 403)\n"
              "  - 现在网关已恢复\n"
              "  - 巡检任务继续保留")
    assert observe_claude_pane(_pane(report)).transient_error is False
