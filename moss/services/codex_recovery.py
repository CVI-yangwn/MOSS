"""Bounded recovery for TUI turns that stop after transient model errors.

Originally Codex-only (429 / model capacity). The gateway in front of our
models also hands Claude Code raw failures like

    Error: 503: {"type":"insufficient_quota","message":"No upstream available:
    no SK with positive balance"}

which ends the turn and leaves the pane sitting at the prompt until a human
notices. The manager is generic over the harness now: one instance watches
Codex panes, one watches Claude Code panes, and both share the same bounded
state machine (detect -> backoff -> resend -> recovered/exhausted).
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable

from ..sessions.tmux_sessions import list_tmux_sessions
from ..sessions.tmux_input import send_tmux_prompt

log = logging.getLogger(__name__)

_RATE_LIMIT_RE = re.compile(
    r"^\s*■\s*exceeded\s+retry\s+limit,\s*last\s+status:\s*429\s+Too\s+Many\s+Requests,\s*"
    r"request\s+id:\s*(req_[A-Za-z0-9_-]+)",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)
_CAPACITY_RE = re.compile(
    r"^\s*[⚠!]\s*Selected\s+model\s+is\s+at\s+capacity\.\s*Please\s+try\s+a\s+different\s+model\.",
    re.IGNORECASE | re.MULTILINE,
)
_TURN_ACTIVITY_RE = re.compile(r"^\s*[•■]\s+", re.MULTILINE)
_PROMPT_RE = re.compile(r"^\s*›\s*(.*?)\s*$", re.MULTILINE)
_BUSY_RE = re.compile(
    r"(?:Working\s*\(|Waiting for background terminal|esc to interrupt)",
    re.IGNORECASE,
)

# --- Claude Code ---------------------------------------------------------
# Claude Code renders a failed turn as a red `Error: <status>: <body>` line and
# drops back to its input box. The box is a line starting with U+276F; while the
# model is streaming, the pane instead shows `(esc to interrupt)`.
_CLAUDE_ERROR_RE = re.compile(
    # Claude prefixes errors with UI chrome (for example `● API Error:`), and
    # the gateway uses both `429 ...` and `...(429) ...` forms.
    r"^\s*[^\n]*?(?:API\s+)?Error:\s*(?:[^\n]*?\()?"
    r"(?P<code>\d{3})\)?\b(?P<detail>[^\n]*)$",
    re.IGNORECASE | re.MULTILINE,
)
_CLAUDE_PROMPT_RE = re.compile(r"^\s*\u276f(?P<text>.*)$", re.MULTILINE)
_CLAUDE_GOAL_CLEARED_RE = re.compile(r"^\s*\u25cf?\s*Goal cleared after an unrecoverable error")
_CLAUDE_BUSY_RE = re.compile(r"esc to interrupt", re.IGNORECASE)
_CLAUDE_TYPE_RE = re.compile(r'"(?:type|error)"\s*:\s*"([A-Za-z0-9_.\-]+)"')

# Lines that may legitimately sit between a terminal error and the input box.
# Anything else means the session kept working after the error (or is merely
# printing it while debugging, as this very guard is), so the turn is not dead.
_CLAUDE_TAIL_NOISE = re.compile(
    r"^\s*(?:"
    r""
    r"|[\u2500\u2501\u2550]{2,}.*"              # box borders, titled or not
    r"|\u276f.*"                              # the input box itself
    r"|\u23f5\u23f5.*"                          # status hint line
    r"|.*(?:shift\+tab to cycle|for agents).*"
    r"|new task\?.*"
    r"|\u273b.*"                              # spinner/footer chrome (never content)
    r")\s*$",
    re.IGNORECASE,
)

# Codes worth another attempt: throttling, gateway quota/upstream outages, and
# 5xx. 400/401/403/404/422 are configuration problems - retrying just burns the
# budget, so they are deliberately absent.
_CLAUDE_TRANSIENT_CODES = {402, 408, 409, 425, 429, 500, 502, 503, 504, 529}
_CLAUDE_TRANSIENT_HINTS = (
    "insufficient_quota",
    "no upstream available",
    "no sk with positive balance",
    "service_unavailable",
    "rate_limit",
    "rate limit",
    "too many requests",
    "overloaded",
    "upstream",
    "quota",
    "used up your points",
    "capacity",
    "try again",
)


def _bool_env(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _float_env(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def _int_env(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def _retry_delays(env_name: str) -> tuple[float, ...]:
    raw = os.environ.get(env_name, "0,5,10")
    delays: list[float] = []
    for item in raw.split(","):
        try:
            delays.append(max(0.0, float(item.strip())))
        except ValueError:
            continue
    return tuple(min(10.0, delay) for delay in delays) or (0.0, 5.0, 10.0)


def _iso_timestamp(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


@dataclass(frozen=True)
class PaneObservation:
    request_id: str | None
    transient_key: str | None
    error_type: str
    prompt: str
    idle: bool
    # Claude Code drops an active /goal when a turn dies on an auth-looking
    # error; a plain "继续" then resumes without the goal's stop hook.
    goal_cleared: bool = False

    @property
    def rate_limited(self) -> bool:
        return bool(self.request_id)

    @property
    def transient_error(self) -> bool:
        return bool(self.transient_key)


@dataclass
class RecoveryState:
    status: str = "normal"
    attempts: int = 0
    first_seen_at: float | None = None
    last_seen_at: float | None = None
    last_sent_at: float | None = None
    next_retry_at: float | None = None
    outcome_deadline: float | None = None
    request_id: str = ""
    prompt: str = ""
    error_type: str = ""
    error: str = ""
    # Slow phase after the fast attempts: one retry every slow interval, so a
    # gateway outage of hours still ends with the session working again.
    slow_attempts: int = 0
    slow_next_at: float | None = None


def observe_pane(content: str) -> PaneObservation:
    """Recognize Codex terminal transient outcomes in the visible pane."""
    text = content or ""
    error_matches: list[tuple[int, int, str | None, str, str]] = []
    for match in _RATE_LIMIT_RE.finditer(text):
        request_id = match.group(1)
        error_matches.append((match.start(), match.end(), request_id, request_id, "rate_limit"))
    for match in _CAPACITY_RE.finditer(text):
        error_matches.append((match.start(), match.end(), None, "model_capacity", "capacity"))
    activity = list(_TURN_ACTIVITY_RE.finditer(text))
    latest_error = max(error_matches, default=None, key=lambda item: item[0])
    terminal_error = latest_error if latest_error and (not activity or latest_error[0] >= activity[-1].start()) else None
    request_id = terminal_error[2] if terminal_error else None
    transient_key = terminal_error[3] if terminal_error else None
    error_type = terminal_error[4] if terminal_error else ""
    prompts = list(_PROMPT_RE.finditer(text))
    prompt = prompts[-1].group(1).strip() if prompts else ""
    # Tmux panes commonly retain a prior turn's `Working` row. Only status
    # rendered after the latest terminal outcome/prompt describes this turn.
    tail_start = terminal_error[1] if terminal_error else (prompts[-1].end() if prompts else 0)
    idle = bool(prompts) and not _BUSY_RE.search(text[tail_start:])
    return PaneObservation(request_id=request_id, transient_key=transient_key, error_type=error_type, prompt=prompt, idle=idle)


def _claude_error_type(code: str, detail: str) -> str:
    body = detail.lower()
    if code == "429" or "rate_limit" in body or "rate limit" in body or "too many requests" in body:
        return "rate_limit"
    if any(hint in body for hint in ("quota", "balance", "used up your points")):
        return "quota"
    if code == "529" or "overloaded" in body or "capacity" in body:
        return "overloaded"
    return f"http_{code}"


def _claude_transient_key(code: str, detail: str) -> str:
    """Stable id for one failure, so repeats are recognized as the same turn."""
    match = _CLAUDE_TYPE_RE.search(detail)
    if match:
        return f"{code}:{match.group(1)}"
    kind = _claude_error_type(code, detail)
    return f"{code}:{kind}"


def _claude_is_transient(code: str, detail: str) -> bool:
    try:
        code_number = int(code)
    except (TypeError, ValueError):
        code_number = -1
    if code_number in _CLAUDE_TRANSIENT_CODES:
        return True
    body = detail.lower()
    return any(hint in body for hint in _CLAUDE_TRANSIENT_HINTS)


def _claude_error_tail(text: str, start: int, end: int) -> str:
    """The pane text after an error, with the error's own wrapped lines eaten.

    A long JSON body wraps in the pane, and the wrapped remainder lands on the
    next physical line. Two signals say the following line is really part of the
    same error: the JSON body is not brace-balanced yet, or the error line ran
    out to the pane width (so it must have wrapped).
    """
    segment = text[start:end]
    width = max((len(line) for line in text.splitlines()), default=0)
    depth = segment.count("{") - segment.count("}")
    request_id_pending = "request id:" in segment.lower()
    # The match stops before the error line's own newline; step over it so
    # the loop below starts on the next physical line.
    line_start = text.rfind("\n", 0, end) + 1
    own_message = bool(re.match(r"(?:\u25cf\s|(?:API\s+)?Error)", text[line_start:end]))
    wraps = 0
    consumed = 1 if text[end:end + 1] == "\n" else 0
    for line in text[end + consumed:].splitlines(keepends=True):
        if request_id_pending and not line.strip():
            consumed += len(line)
            continue
        request_id_wrap = request_id_pending and re.fullmatch(
            r"\s*[A-Za-z0-9_-]{8,}\s*", line.rstrip("\n")
        )
        # Claude Code itself wraps a long message onto indented lines that are
        # shorter than the pane; treat those as the same error too.
        # Only for an error that is its own message (starts at column 0 or
        # with the ● bullet) and for a few lines, so a report that merely
        # quotes the error inside indented prose is not mistaken for one.
        indented_wrap = (own_message and wraps < 4 and bool(re.match(r"  \S", line))
                         and not line.lstrip().startswith("\u23bf"))
        if depth <= 0 and not (width and len(segment) >= width - 1) and not request_id_wrap and not indented_wrap:
            break
        if indented_wrap:
            wraps += 1
        body = line.rstrip("\n")
        depth += body.count("{") - body.count("}")
        segment = body
        consumed += len(line)
        request_id_pending = False
    return text[end + consumed:]


def _claude_error_is_terminal(text: str, start: int, end: int) -> bool:
    """True when only prompt chrome follows the error line.

    A session can print this error while *working on* it - reading logs, editing
    this guard, pasting a report. Only a failure that is the last thing on
    screen, with nothing but the input box below, is a dead turn.
    """
    in_goal_notice = False
    for line in _claude_error_tail(text, start, end).splitlines():
        if not line.strip():
            continue
        if _CLAUDE_GOAL_CLEARED_RE.match(line):
            in_goal_notice = True
            continue
        if in_goal_notice and re.match(r"  \S", line):
            continue
        in_goal_notice = False
        if _CLAUDE_TAIL_NOISE.match(line):
            continue
        return False
    return True


def observe_claude_pane(content: str) -> PaneObservation:
    """Recognize Claude Code terminal transient outcomes in the visible pane."""
    text = content or ""
    errors: list[tuple[int, int, str, str, str]] = []
    for match in _CLAUDE_ERROR_RE.finditer(text):
        code = match.group("code")
        detail = match.group("detail") or ""
        if not _claude_is_transient(code, detail):
            continue
        if not _claude_error_is_terminal(text, match.start(), match.end()):
            continue
        key = _claude_transient_key(code, detail)
        errors.append((match.start(), match.end(), key, key, _claude_error_type(code, detail)))
    latest_error = max(errors, default=None, key=lambda item: item[0])
    prompts = list(_CLAUDE_PROMPT_RE.finditer(text))
    prompt = prompts[-1].group("text").strip() if prompts else ""
    if latest_error is None:
        # No failure on screen. Still report idleness: callers use it to clear a
        # previous detection once the session is back at its prompt.
        idle = bool(prompts) and not _CLAUDE_BUSY_RE.search(text)
        return PaneObservation(None, None, "", prompt, idle)
    tail = text[latest_error[1]:]
    idle = bool(prompts) and not _CLAUDE_BUSY_RE.search(tail)
    goal_cleared = any(_CLAUDE_GOAL_CLEARED_RE.match(line) for line in tail.splitlines())
    return PaneObservation(
        request_id=latest_error[2],
        transient_key=latest_error[3],
        error_type=latest_error[4],
        prompt=prompt,
        idle=idle,
        goal_cleared=goal_cleared,
    )


def claude_goal_for_tmux(tmux_name: str) -> str:
    """The last ``/goal`` text of the Claude session running in ``tmux_name``.

    Pane -> session id comes from the SessionStart hook binding; the goal text
    from the session transcript. Returns "" when either is unknown.
    """
    import glob
    import json

    from ..paths import get_projects_dirs

    try:
        pane = subprocess.run(["tmux", "list-panes", "-t", tmux_name, "-F", "#{pane_id}"],
                              capture_output=True, text=True, timeout=3).stdout.split()
        binding = os.path.join(os.path.expanduser("~"), ".moss", "session_hooks", "panes",
                               f"{pane[0].lstrip('%')}.json") if pane else ""
        with open(binding, encoding="utf-8") as stream:
            session_id = str(json.load(stream).get("session_id") or "")
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return ""
    if not re.fullmatch(r"[0-9a-f-]{36}", session_id):
        return ""
    goal = ""
    for projects in get_projects_dirs():
        for path in glob.glob(os.path.join(projects, "*", f"{session_id}.jsonl")):
            try:
                with open(path, encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        if "Goal set: " not in line:
                            continue
                        match = re.search(r"Goal set: (.+?)(?:</local-command-stdout>|$)", line_text(line), re.S)
                        if match:
                            goal = match.group(1).strip()
            except OSError:
                continue
    return goal


def line_text(raw: str) -> str:
    """Flatten one transcript JSONL record to its text content."""
    import json

    try:
        record = json.loads(raw)
    except ValueError:
        return ""
    content = record.get("content")
    message = record.get("message")
    if isinstance(message, dict):
        content = message.get("content", content)
    if isinstance(content, list):
        content = " ".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return content if isinstance(content, str) else ""


def capture_visible_pane(tmux_name: str) -> str:
    """Capture only the visible pane so stale scrollback cannot trigger retry."""
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-pt", tmux_name],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def _tmux_key(target: str) -> str:
    """Canonical state key: the tmux session name, not a `name:window.pane`.

    The Claude harness resolves a pane target while the poller walks session
    names. Both must land in the same state slot, otherwise the UI reports
    "normal" for a session the manager is actively retrying.
    """
    return (target or "").split(":", 1)[0].strip()


class TransientRecoveryManager:
    """Detect a terminal transient error, then resend a bounded "continue".

    ``harness`` selects which tmux sessions this instance watches and
    ``env_prefix`` namespaces its knobs (and its ``retry:`` state keys), so the
    Codex and Claude instances never share a budget.
    """

    def __init__(
        self,
        *,
        harness: str = "codex",
        env_prefix: str = "MOSS_CODEX_429",
        observe_fn: Callable[[str], PaneObservation] | None = None,
        capture_fn: Callable[[str], str] = capture_visible_pane,
        send_fn: Callable[[str, str], dict] = send_tmux_prompt,
        now_fn: Callable[[], float] = time.time,
        enabled: bool | None = None,
        delays: Iterable[float] | None = None,
        max_attempts: int | None = None,
        outcome_timeout: float | None = None,
        retry_message: str | None = None,
        max_sends_per_poll: int | None = None,
        slow_interval: float | None = None,
        slow_max_attempts: int | None = None,
        goal_fn: Callable[[str], str] | None = None,
    ):
        self.harness = harness
        self.env_prefix = env_prefix
        self.observe_fn = observe_fn or observe_pane
        self.capture_fn = capture_fn
        self.send_fn = send_fn
        self.now_fn = now_fn
        self.enabled = _bool_env(f"{env_prefix}_AUTO_RETRY", True) if enabled is None else enabled
        configured_delays = tuple(delays) if delays is not None else _retry_delays(f"{env_prefix}_RETRY_DELAYS")
        self.delays = tuple(min(10.0, max(0.0, delay)) for delay in configured_delays)
        self.max_attempts = max(
            20,
            _int_env(f"{env_prefix}_MAX_ATTEMPTS", 20, 20)
            if max_attempts is None
            else max_attempts,
        )
        self.outcome_timeout = min(
            10.0,
            _float_env(f"{env_prefix}_OUTCOME_TIMEOUT", 10.0, 1.0)
            if outcome_timeout is None
            else max(1.0, outcome_timeout),
        )
        self.retry_message = (
            os.environ.get(f"{env_prefix}_RETRY_MESSAGE", "继续").strip()
            if retry_message is None
            else retry_message.strip()
        ) or "继续"
        self.max_sends_per_poll = (
            _int_env(f"{env_prefix}_MAX_SENDS_PER_POLL", 2, 1)
            if max_sends_per_poll is None
            else max(1, max_sends_per_poll)
        )
        self.slow_interval = (
            _float_env(f"{env_prefix}_SLOW_RETRY_SECONDS", 600.0, 60.0)
            if slow_interval is None else max(0.0, slow_interval)
        )
        # 36 x 10 min: keep trying for about six hours of outage.
        self.slow_max_attempts = (
            _int_env(f"{env_prefix}_SLOW_MAX_ATTEMPTS", 36, 0)
            if slow_max_attempts is None else max(0, slow_max_attempts)
        )
        self.goal_fn = goal_fn
        self._states: dict[str, RecoveryState] = {}
        self._lock = threading.Lock()
        self._poll_lock = threading.Lock()

    def _budget_allows(self, state: RecoveryState, now: float) -> bool:
        """Fast attempts first; then one slow retry per interval; then stop."""
        if state.attempts < self.max_attempts:
            return True
        if state.slow_attempts >= self.slow_max_attempts:
            state.status = "exhausted"
            state.next_retry_at = None
            return False
        if state.slow_next_at is None:
            state.slow_next_at = now + self.slow_interval
        if now < state.slow_next_at:
            state.status = "backoff"
            state.next_retry_at = state.slow_next_at
            return False
        state.next_retry_at = min(state.next_retry_at or now, now)
        return True

    @staticmethod
    def _reset_budget(state: RecoveryState) -> None:
        state.attempts = 0
        state.slow_attempts = 0
        state.slow_next_at = None

    def _delay_for(self, attempts: int) -> float:
        if not self.delays:
            return 0.0
        return max(0.0, self.delays[min(attempts, len(self.delays) - 1)])

    def _public(self, state: RecoveryState, now: float, sent_now: bool = False) -> dict:
        return {
            "enabled": self.enabled,
            "status": state.status,
            "attempts": state.attempts,
            "maxAttempts": self.max_attempts,
            "slowAttempts": state.slow_attempts,
            "requestId": state.request_id or None,
            "errorType": state.error_type or None,
            "prompt": state.prompt or None,
            "firstSeenAt": _iso_timestamp(state.first_seen_at),
            "lastSeenAt": _iso_timestamp(state.last_seen_at),
            "lastSentAt": _iso_timestamp(state.last_sent_at),
            "nextRetryAt": _iso_timestamp(state.next_retry_at),
            "retryInSeconds": (
                round(max(0.0, state.next_retry_at - now), 1)
                if state.next_retry_at is not None
                else None
            ),
            "error": state.error or None,
            "sentNow": sent_now,
        }

    def poll_session(self, tmux_name: str, allow_send: bool = True) -> dict:
        tmux_name = _tmux_key(tmux_name)
        now = self.now_fn()
        with self._lock:
            state = self._states.setdefault(tmux_name, RecoveryState())
            if not self.enabled:
                state.status = "disabled"
                return self._public(state, now)
        # Serialize capture + state transition + send for one manager. Besides
        # the background poller, status/debug callers may request a refreshing
        # poll; without this outer gate they can both observe the same idle
        # error before either records its send.
        with self._poll_lock:
            return self._poll_session_locked(tmux_name, allow_send)

    def _poll_session_locked(self, tmux_name: str, allow_send: bool = True) -> dict:
        now = self.now_fn()
        observation = self.observe_fn(self.capture_fn(tmux_name))
        with self._lock:
            state = self._states.setdefault(tmux_name, RecoveryState())

            if not observation.transient_error:
                if state.status == "retrying" and observation.idle:
                    state.status = "recovered"
                    self._reset_budget(state)
                    state.next_retry_at = None
                    state.outcome_deadline = None
                    state.request_id = ""
                    state.error_type = ""
                    state.error = ""
                elif state.status == "retrying":
                    state.last_seen_at = now
                elif state.status not in {"normal", "recovered"}:
                    state.status = "normal"
                    self._reset_budget(state)
                    state.next_retry_at = None
                    state.outcome_deadline = None
                    state.request_id = ""
                    state.error_type = ""
                    state.error = ""
                return self._public(state, now)

            log.info(
                "%s transient recovery detected tmux=%s type=%s key=%s idle=%s",
                self.harness, tmux_name, observation.error_type,
                observation.transient_key, observation.idle,
            )

            new_error = observation.transient_key != state.request_id
            if new_error:
                new_user_turn = (
                    state.status == "exhausted"
                    and observation.prompt
                    and observation.prompt != state.prompt
                    and observation.prompt != self.retry_message
                )
                if new_user_turn:
                    self._reset_budget(state)
                    state.first_seen_at = now
                if state.first_seen_at is None:
                    state.first_seen_at = now
                state.request_id = observation.transient_key or ""
                state.prompt = observation.prompt
                state.last_seen_at = now
                state.outcome_deadline = None
                state.error_type = observation.error_type
                state.error = ""
                if not self._budget_allows(state, now):
                    return self._public(state, now)
                state.status = "detected"
                state.next_retry_at = now + self._delay_for(state.attempts)
            else:
                state.last_seen_at = now
                if state.status == "retrying":
                    if state.outcome_deadline is None or now < state.outcome_deadline:
                        return self._public(state, now)
                    state.status = "detected"
                    state.next_retry_at = now

            if not self._budget_allows(state, now):
                return self._public(state, now)
            if not observation.idle or state.next_retry_at is None or now < state.next_retry_at:
                if not observation.idle:
                    log.info("%s transient recovery waiting for idle pane tmux=%s", self.harness, tmux_name)
                return self._public(state, now)
            if not allow_send:
                return self._public(state, now)

            message = self.retry_message
            if observation.goal_cleared and self.goal_fn is not None:
                goal = self.goal_fn(tmux_name)
                if goal:
                    message = f"/goal {goal}"
            result = self.send_fn(tmux_name, message)
            if not result.get("success"):
                state.status = "send_failed"
                state.error = str(result.get("error") or result.get("message") or "tmux send failed")
                state.next_retry_at = now + self._delay_for(state.attempts)
                log.warning(
                    "%s transient recovery send failed tmux=%s error=%s",
                    self.harness, tmux_name, state.error,
                )
                return self._public(state, now)

            if state.attempts < self.max_attempts:
                state.attempts += 1
            else:
                state.slow_attempts += 1
                state.slow_next_at = None
            state.status = "retrying"
            state.last_sent_at = now
            state.next_retry_at = None
            state.outcome_deadline = now + self.outcome_timeout
            log.warning(
                "%s transient recovery sent tmux=%s attempt=%d/%d type=%s key=%s",
                self.harness,
                tmux_name,
                state.attempts,
                self.max_attempts,
                state.error_type,
                state.request_id,
            )
            return self._public(state, now, sent_now=True)

    def poll_all(self) -> list[dict]:
        results = []
        live_names = set()
        sends = 0
        for item in list_tmux_sessions(force_refresh=True):
            if item.get("agentType") != self.harness or not item.get("name"):
                continue
            tmux_name = str(item["name"])
            live_names.add(tmux_name)
            result = self.poll_session(tmux_name, allow_send=sends < self.max_sends_per_poll)
            if result.get("sentNow"):
                sends += 1
            results.append({"tmuxSession": tmux_name, **result})
        with self._lock:
            for stale_name in set(self._states) - live_names:
                self._states.pop(stale_name, None)
        return results

    def status_for(self, tmux_name: str, refresh: bool = False) -> dict:
        tmux_name = _tmux_key(tmux_name)
        if refresh:
            return self.poll_session(tmux_name)
        if not self.enabled:
            return {"enabled": False, "status": "disabled", "attempts": 0, "maxAttempts": self.max_attempts}
        now = self.now_fn()
        with self._lock:
            state = self._states.get(tmux_name)
            if state:
                return self._public(state, now)
        observation = self.observe_fn(self.capture_fn(tmux_name))
        if observation.transient_error:
            return {
                "enabled": self.enabled,
                "status": "detected",
                "attempts": 0,
                "maxAttempts": self.max_attempts,
                "requestId": observation.request_id,
                "errorType": observation.error_type or None,
                "prompt": observation.prompt or None,
                "firstSeenAt": None,
                "lastSeenAt": None,
                "lastSentAt": None,
                "nextRetryAt": None,
                "retryInSeconds": None,
                "error": None,
            }
        return {"enabled": self.enabled, "status": "normal", "attempts": 0, "maxAttempts": self.max_attempts}


codex_429_recovery = TransientRecoveryManager(
    harness="codex",
    env_prefix="MOSS_CODEX_429",
    observe_fn=observe_pane,
)

# Claude Code hits the same gateway: quota/upstream 503s, 429s and 529s all end
# the turn and leave the pane idle until someone types "continue".
claude_transient_recovery = TransientRecoveryManager(
    harness="claude",
    env_prefix="MOSS_CLAUDE_TRANSIENT",
    observe_fn=observe_claude_pane,
    goal_fn=claude_goal_for_tmux,
)
