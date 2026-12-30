import threading
import time

from moss.services.codex_recovery import TransientRecoveryManager, observe_pane


def _pane(request_id: str = "req_first", prompt: str = "继续", prefix: str = "") -> str:
    return (
        f"{prefix}\n"
        "■ exceeded retry limit, last status: 429 Too Many Requests, request id:\n"
        f"{request_id}\n\n"
        f"› {prompt}\n\n"
        "  gpt-5.6-sol default · ~/work\n"
    )


def test_observe_pane_recognizes_terminal_codex_429():
    observed = observe_pane(_pane())

    assert observed.rate_limited is True
    assert observed.transient_error is True
    assert observed.request_id == "req_first"
    assert observed.error_type == "rate_limit"
    assert observed.idle is True


def test_observe_pane_recognizes_terminal_capacity_warning():
    observed = observe_pane(
        "› Continue\n\n"
        "⚠ Selected model is at capacity. Please try a different model.\n\n"
        "  gpt-5.5 medium · ~/work\n"
    )

    assert observed.transient_error is True
    assert observed.rate_limited is False
    assert observed.request_id is None
    assert observed.error_type == "capacity"
    assert observed.idle is True


def test_observe_pane_ignores_unrelated_429_text():
    observed = observe_pane("• Ran curl and got HTTP 429\n\n› Implement feature\n")

    assert observed.rate_limited is False


def test_observe_pane_ignores_old_429_after_new_activity():
    observed = observe_pane(_pane() + "\n• The retry completed successfully.\n\n› Implement feature\n")

    assert observed.rate_limited is False


def test_observe_pane_does_not_treat_busy_codex_as_idle():
    observed = observe_pane(_pane() + "\n◦ Working (12s • esc to interrupt)\n")

    assert observed.idle is False


def test_observe_pane_ignores_working_rows_from_older_turns():
    observed = observe_pane(
        "◦ Working (12s • esc to interrupt)\n\n"
        "› Previous prompt\n\n"
        "• Started background work\n\n"
        + _pane("req_latest", "Continue task")
        + "\n3 background terminals running\n"
    )

    assert observed.rate_limited is True
    assert observed.request_id == "req_latest"
    assert observed.prompt == "Continue task"
    assert observed.idle is True


def test_recovery_uses_backoff_and_stops_after_success():
    now = [1000.0]
    content = [_pane("req_one")]
    sends = []
    manager = TransientRecoveryManager(
        capture_fn=lambda _name: content[0],
        send_fn=lambda name, message: sends.append((name, message)) or {"success": True},
        now_fn=lambda: now[0],
        enabled=True,
        delays=(10.0, 30.0, 90.0),
        max_attempts=3,
        outcome_timeout=60.0,
    )

    detected = manager.poll_session("codex-one")
    assert detected["status"] == "detected"
    assert detected["retryInSeconds"] == 10.0
    assert sends == []

    now[0] += 9
    assert manager.poll_session("codex-one")["status"] == "detected"
    assert sends == []

    now[0] += 1
    retrying = manager.poll_session("codex-one")
    assert retrying["status"] == "retrying"
    assert retrying["attempts"] == 1
    assert sends == [("codex-one", "继续")]

    now[0] += 5
    manager.poll_session("codex-one")
    assert len(sends) == 1

    content[0] = _pane("req_two")
    detected_again = manager.poll_session("codex-one")
    assert detected_again["status"] == "detected"
    assert detected_again["retryInSeconds"] == 10.0

    now[0] += 10
    manager.poll_session("codex-one")
    assert sends == [("codex-one", "继续"), ("codex-one", "继续")]

    content[0] = "• Recovered and completed the task.\n\n› Implement feature\n"
    recovered = manager.poll_session("codex-one")
    assert recovered["status"] == "recovered"
    assert recovered["attempts"] == 0


def test_recovery_retries_capacity_warning_like_429():
    now = [1000.0]
    content = [
        "› Summarize recent commits\n\n"
        "⚠ Selected model is at capacity. Please try a different model.\n\n"
        "  gpt-5.5 medium · ~/work\n"
    ]
    sends = []
    manager = TransientRecoveryManager(
        capture_fn=lambda _name: content[0],
        send_fn=lambda name, message: sends.append((name, message)) or {"success": True},
        now_fn=lambda: now[0],
        enabled=True,
        delays=(0.0,),
        max_attempts=1,
    )

    status = manager.poll_session("capacity-codex")

    assert status["status"] == "retrying"
    assert status["errorType"] == "capacity"
    assert status["sentNow"] is True
    assert sends == [("capacity-codex", "继续")]


def test_concurrent_polls_send_capacity_retry_only_once():
    sends = []
    entered = threading.Barrier(2)

    def capture(_name):
        # Make the second caller overlap the first poll instead of merely
        # running after it has already updated state.
        try:
            entered.wait(timeout=0.2)
        except threading.BrokenBarrierError:
            pass
        return (
            "› Continue\n\n"
            "⚠ Selected model is at capacity. Please try a different model.\n\n"
            "  gpt-5.5 medium · ~/work\n"
        )

    def send(name, message):
        sends.append((name, message))
        time.sleep(0.02)
        return {"success": True}

    manager = TransientRecoveryManager(
        capture_fn=capture,
        send_fn=send,
        enabled=True,
        delays=(0.0,),
        outcome_timeout=10.0,
    )
    threads = [threading.Thread(target=manager.poll_session, args=("capacity-codex",)) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)

    assert sends == [("capacity-codex", "继续")]
    assert manager.status_for("capacity-codex")["attempts"] == 1


def test_recovery_never_sends_while_codex_is_busy():
    now = [1000.0]
    sends = []
    manager = TransientRecoveryManager(
        capture_fn=lambda _name: _pane() + "\n◦ Working (2s • esc to interrupt)\n",
        send_fn=lambda name, message: sends.append((name, message)) or {"success": True},
        now_fn=lambda: now[0],
        enabled=True,
        delays=(0.0,),
        max_attempts=1,
    )

    status = manager.poll_session("busy-codex")

    assert status["status"] == "detected"
    assert sends == []


def test_recovery_uses_twenty_attempt_floor_and_ten_second_caps():
    now = [1000.0]
    content = [_pane("req_one")]
    sends = []
    manager = TransientRecoveryManager(
        capture_fn=lambda _name: content[0],
        send_fn=lambda name, message: sends.append((name, message)) or {"success": True},
        now_fn=lambda: now[0],
        enabled=True,
        delays=(0.0, 0.0),
        max_attempts=2,
        outcome_timeout=60.0,
        slow_max_attempts=0,
    )

    assert manager.max_attempts == 20
    assert manager.outcome_timeout == 10.0
    assert manager.delays == (0.0, 0.0)
    assert manager.poll_session("limited")["attempts"] == 1
    for attempt in range(2, 21):
        content[0] = _pane(f"req_{attempt}")
        assert manager.poll_session("limited")["attempts"] == attempt
    content[0] = _pane("req_21")
    exhausted = manager.poll_session("limited")

    assert exhausted["status"] == "exhausted"
    assert exhausted["attempts"] == 20
    assert len(sends) == 20

    capped = TransientRecoveryManager(enabled=True, delays=(0.0, 5.0, 30.0))
    assert capped.delays == (0.0, 5.0, 10.0)


def test_failed_send_does_not_consume_an_attempt():
    now = [1000.0]
    manager = TransientRecoveryManager(
        capture_fn=lambda _name: _pane(),
        send_fn=lambda _name, _message: {"success": False, "error": "pane disappeared"},
        now_fn=lambda: now[0],
        enabled=True,
        delays=(0.0,),
        max_attempts=2,
    )

    failed = manager.poll_session("gone")

    assert failed["status"] == "send_failed"
    assert failed["attempts"] == 0
    assert failed["error"] == "pane disappeared"


def test_status_for_reports_detection_without_sending():
    sends = []
    manager = TransientRecoveryManager(
        capture_fn=lambda _name: _pane("req_status"),
        send_fn=lambda name, message: sends.append((name, message)) or {"success": True},
        enabled=True,
        delays=(0.0,),
    )

    status = manager.status_for("status-only")

    assert status["status"] == "detected"
    assert status["requestId"] == "req_status"
    assert sends == []


def test_poll_all_caps_retries_to_avoid_a_rate_limit_stampede(monkeypatch):
    from moss.services import codex_recovery

    monkeypatch.setattr(
        codex_recovery,
        "list_tmux_sessions",
        lambda force_refresh=True: [
            {"name": "codex-one", "agentType": "codex"},
            {"name": "codex-two", "agentType": "codex"},
            {"name": "codex-three", "agentType": "codex"},
            {"name": "pi-one", "agentType": "pi"},
        ],
    )
    sends = []
    manager = TransientRecoveryManager(
        capture_fn=lambda name: _pane(f"req_{name}"),
        send_fn=lambda name, message: sends.append((name, message)) or {"success": True},
        enabled=True,
        delays=(0.0,),
        max_attempts=1,
        max_sends_per_poll=2,
    )

    first = manager.poll_all()
    second = manager.poll_all()

    assert [row["tmuxSession"] for row in first] == ["codex-one", "codex-two", "codex-three"]
    assert sends == [
        ("codex-one", "继续"),
        ("codex-two", "继续"),
        ("codex-three", "继续"),
    ]
    assert sum(bool(row["sentNow"]) for row in first) == 2
    assert sum(bool(row["sentNow"]) for row in second) == 1
