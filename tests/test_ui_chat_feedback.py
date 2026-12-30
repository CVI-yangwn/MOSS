"""Chat-pane feedback and polling behaviour, asserted against index.html.

These cover regressions where the UI stayed silent or busy:
  - history failures reached only console.error, leaving a blank transcript
  - pi/tmux sessions (no chat WebSocket) were labelled "disconnected" in red
  - every refresh ran on a bare setInterval, so hidden tabs kept polling
"""

from pathlib import Path


HTML = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()


def _fn(name: str, end: str = "\n    }") -> str:
    return HTML.split(name, 1)[1].split(end, 1)[0]


def test_history_failures_are_surfaced_with_actionable_text():
    assert 'v-if="historyError" class="chat-error-banner" role="alert"' in HTML
    assert "{{ historyError.title }}" in HTML
    assert "{{ historyError.detail }}" in HTML
    assert 'v-if="historyError.canRetry" @click="loadHistory()"' in HTML

    describe = _fn("function describeHistoryFailure(status, serverError)")
    assert "if (status === 403)" in describe
    assert "You do not have access to this session" in describe
    assert "if (status === 404)" in describe
    assert "no longer available" in describe
    assert "Could not reach MOSS" in describe

    # Permission failures are not retryable; transient ones are.
    load = _fn("async function loadHistory()", "\n    async function loadMoreHistory")
    assert "failure.httpStatus = resp.status;" in load
    assert "historyError.value = { ...described, canRetry: e.httpStatus !== 403 };" in load


def test_polling_also_reports_permanent_history_failures():
    poll = _fn("async function pollNewMessages(force = false)", "\n    async function pollWaitingState")
    assert "if (resp.status === 403 || resp.status === 404)" in poll
    assert "historyError.value = { ...described, canRetry: resp.status !== 403 };" in poll
    # A recovered poll clears the banner.
    assert "historyError.value = null;" in poll


def test_server_side_truncation_is_disclosed():
    assert 'v-if="historyTruncated" class="history-truncated"' in HTML
    assert "Use Export for the full history." in HTML
    assert "historyTruncated.value = Boolean(data.uiCompacted);" in HTML


def test_paging_trusts_server_has_more_flag():
    load = _fn("async function loadHistory()", "\n    async function loadMoreHistory")
    assert "typeof data.hasMore === 'boolean'" in load
    assert "? data.hasMore" in load


def test_polling_harnesses_are_not_reported_as_disconnected():
    assert "const sessionUsesWebSocket = computed(() => Boolean(" in HTML
    assert "websocketPathForSession(selectedSession.value)" in HTML

    label = _fn("const connLabel = computed(() => {", "\n    });")
    assert "if (!sessionUsesWebSocket.value) return `polling (${POLL_IDLE_MS / 1000}s)`;" in label
    assert "polling (1.5s)" not in HTML  # the old hardcoded, wrong interval

    health = _fn("const connHealth = computed(() => {", "\n    });")
    assert "if (connState.value === 'connected' || !sessionUsesWebSocket.value) return 'ok';" in health

    # Neutral styling for polling-by-design, red reserved for real breakage.
    assert ".conn-status.polling { color: var(--text-muted); }" in HTML
    assert ".dot.polling { background: var(--text-muted); }" in HTML
    assert ":title=\"connTitle\"" in HTML


def test_poll_interval_constants_drive_both_label_and_scheduler():
    assert "const POLL_IDLE_MS = 5000;" in HTML
    assert "const POLL_FAST_MS = 1500;" in HTML
    assert "const interval = (now < fastPollUntil || _tmuxActivity === 'busy') ? POLL_FAST_MS : POLL_IDLE_MS;" in HTML


def test_background_refreshes_pause_while_the_tab_is_hidden():
    managed = _fn("function managedPoll(fn, intervalMs, { name = '', when = null, runWhenHidden = false } = {}) {", "\n    function stopManagedPolls")
    assert "if (!poller.runWhenHidden && document.visibilityState !== 'visible') return;" in managed
    assert "if (poller.when && !poller.when()) return;" in managed

    for target in ("loadSessions", "loadTmuxSessions", "loadAttention",
                   "checkAppVersion", "loadCollabRoomSnapshot"):
        assert f"managedPoll({target}," in HTML

    # Chat/waiting pollers keep their own timers but must respect visibility.
    poll = _fn("async function pollNewMessages(force = false)", "\n    async function pollWaitingState")
    assert "if (!force && document.visibilityState !== 'visible') return;" in poll
    waiting = _fn("async function pollWaitingState()", "\n    function startWaitingPoll")
    assert "if (document.visibilityState !== 'visible') return;" in waiting

    # And returning to the foreground catches up on what was skipped.
    visibility = HTML.split("document.addEventListener('visibilitychange'", 1)[1].split("});", 1)[0]
    assert "loadSessions();" in visibility
    assert "loadTmuxSessions();" in visibility
    assert "pollNewMessages(true);" in visibility

    assert "stopManagedPolls();" in HTML


def test_absent_voice_server_is_reprobed_slowly():
    assert "managedPoll(checkVoiceAvailable, 60000, { name: 'voice', when: () => voiceState.available !== false });" in HTML
    assert "managedPoll(checkVoiceAvailable, 600000, { name: 'voice-slow', when: () => voiceState.available === false });" in HTML


def test_attention_inbox_polls_even_while_another_scope_is_open():
    assert "managedPoll(loadAttention, 15000, { name: 'attention' });" in HTML
    assert "name: 'attention', when:" not in HTML


def test_inbox_exposes_idle_cleanup_and_session_runtime_states():
    assert ">Inbox <span v-if=\"attentionItems.length\"" in HTML
    assert "item.payload?.action === 'kill_idle_session'" in HTML
    assert "runAttentionAction(item, 'kill')" in HTML
    assert "sessionRuntimeStatus(entry.session)" in HTML
    assert "Working" in HTML and "Needs you" in HTML and "Idle" in HTML


def test_rename_sends_display_name_only():
    """The rename request must not ask for a tmux rename.

    The tmux session name is part of the session id, so renaming it would orphan
    ownership records, pins, archives and attention rows. The UI previously sent
    renameTmux: true to an endpoint that did not exist at all (404).
    """
    assert "/name?harness=" in HTML
    assert "renameTmux" not in HTML
    assert "JSON.stringify({ name: next.trim() })" in HTML
