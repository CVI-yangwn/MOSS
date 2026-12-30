"""Task-progress watchdog: notice agents that are stuck, looping or broken.

``scripts/watchdog.sh`` only keeps the MOSS process alive. This loop looks at
each live agent session instead and raises one Attention event per incident:

* ``error``   - the pane shows a startup/API failure (403, bad key, no CLI)
* ``menu``    - the agent has been waiting on a permission/plan menu too long
* ``stalled`` - "busy" with no new transcript entries and an unchanged pane
* ``loop``    - the same tool call with the same input repeated many times

Detection is deterministic and cheap (pane tail + message counts + the last
few history entries), so it can run every minute. Each incident is keyed by
when it started, so it is reported once and re-armed after it clears.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = float(os.environ.get("MOSS_PROGRESS_WATCHDOG_INTERVAL", "60"))
MENU_SECONDS = float(os.environ.get("MOSS_PROGRESS_WATCHDOG_MENU_SECONDS", str(10 * 60)))
STALL_SECONDS = float(os.environ.get("MOSS_PROGRESS_WATCHDOG_STALL_SECONDS", str(30 * 60)))
LOOP_REPEATS = int(os.environ.get("MOSS_PROGRESS_WATCHDOG_LOOP_REPEATS", "5"))
# An error must still be on screen this long before it is reported, so a
# blip that the agent (or MOSS's transient recovery) gets past stays quiet.
ERROR_GRACE_SECONDS = float(os.environ.get("MOSS_PROGRESS_WATCHDOG_ERROR_GRACE_SECONDS", "300"))

_ERROR_PATTERNS = [
    (re.compile(r"Unable to connect to Anthropic|Failed to connect to \S+: Status 40[13]"), "连不上模型服务（网络 / 代理 / API key）"),
    (re.compile(r"Invalid API key|Please run /login|Not logged in|authentication_error"), "API key 无效或没有配置"),
    (re.compile(r"API Error: (?:5\d\d|429)|overloaded_error"), "模型接口持续报错（限流或服务异常）"),
    (re.compile(r"command not found|cannot execute binary"), "agent 命令没有装好"),
]
# Spinners, elapsed timers and token counters change while nothing happens;
# drop them before comparing pane snapshots.
_VOLATILE = re.compile(r"\d+(?:\.\d+)?\s*(?:ms|[smhk]\b)?|[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏✻✶✳✢·*●○◐◓◑◒]+")


@dataclass
class _Track:
    activity: str = ""
    activity_since: float = 0.0
    message_count: int = -1
    progress_at: float = 0.0
    pane_digest: str = ""
    error_since: float | None = None
    reported: dict[str, float] = field(default_factory=dict)  # kind -> incident start
    event_ids: dict[str, str] = field(default_factory=dict)   # kind -> attention event id
    cleared: list[str] = field(default_factory=list)           # event ids to auto-resolve
    owner: str = ""


_TRACKS: dict[str, _Track] = {}


def pane_digest(text: str) -> str:
    stable = _VOLATILE.sub("", "\n".join(line.rstrip() for line in (text or "").splitlines()[-20:]))
    return hashlib.sha1(stable.encode("utf-8", "replace")).hexdigest()


def pane_error(text: str) -> tuple[str, str] | None:
    """Return (reason, evidence line) when the pane tail shows a hard failure."""
    # Only the last screenful: older lines are often the agent quoting errors.
    lines = [line for line in (text or "").splitlines() if line.strip()]
    tail = "\n".join(lines[-12:])
    for pattern, reason in _ERROR_PATTERNS:
        for line in reversed(tail.splitlines()):
            if pattern.search(line):
                return reason, line.strip()[:200]
    return None


def recoverable_by_moss(pane: str) -> bool:
    """True when MOSS's transient recovery will retry this dead turn itself
    (gateway 403/429/5xx); reporting it would only duplicate that work."""
    try:
        from .codex_recovery import observe_claude_pane
        return observe_claude_pane(pane).transient_error
    except Exception:  # noqa: BLE001
        return False


def repeated_tool_call(messages: list[dict], repeats: int = LOOP_REPEATS) -> str:
    """Name of a tool called ``repeats`` times in a row with identical input,
    within the current turn. A scheduled check that runs the same command once
    per user prompt is not a loop."""
    calls: list[tuple[str, str]] = []
    for message in messages:
        if message.get("role") == "user":
            calls = []
            continue
        if message.get("role") != "assistant":
            continue
        for part in message.get("parts") or []:
            if part.get("type") == "tool_use":
                calls.append((str(part.get("name") or ""), str(part.get("inputSummary") or "")))
    if len(calls) < repeats:
        return ""
    last = calls[-repeats:]
    return last[0][0] if all(call == last[0] for call in last) else ""


def assess(key: str, *, activity: str, message_count: int, pane: str,
           history: list[dict] | None, now: float, recovering: bool | None = None) -> list[dict]:
    """Update this session's track and return newly opened incidents."""
    track = _TRACKS.setdefault(key, _Track(activity_since=now, progress_at=now))
    if activity != track.activity:
        track.activity, track.activity_since = activity, now
    digest = pane_digest(pane)
    if message_count != track.message_count or digest != track.pane_digest:
        track.message_count, track.pane_digest, track.progress_at = message_count, digest, now

    active: dict[str, dict] = {}
    error = pane_error(pane) if activity != "busy" else None
    if error and (recoverable_by_moss(pane) if recovering is None else recovering):
        error = None
    if error:
        track.error_since = track.error_since if track.error_since is not None else now
        if now - track.error_since >= ERROR_GRACE_SECONDS or "error" in track.reported:
            active["error"] = {"title": "Agent 出错了", "summary": f"{error[0]}：{error[1]}"}
    else:
        track.error_since = None
    if activity == "waiting" and now - track.activity_since >= MENU_SECONDS:
        minutes = int((now - track.activity_since) // 60)
        active["menu"] = {"title": "Agent 在等你操作", "summary": f"卡在确认菜单上已经 {minutes} 分钟，打开 Remote 或用 Keys 处理。"}
    if activity == "busy" and now - track.progress_at >= STALL_SECONDS:
        minutes = int((now - track.progress_at) // 60)
        active["stalled"] = {"title": "Agent 可能卡住了", "summary": f"显示在运行，但 {minutes} 分钟没有任何新输出。"}
    tool = repeated_tool_call(history or []) if activity == "busy" and history else ""
    if tool:
        active["loop"] = {"title": "Agent 可能在死循环", "summary": f"连续 {LOOP_REPEATS} 次用相同参数调用 {tool}。"}

    opened = []
    for kind, info in active.items():
        if kind not in track.reported:
            track.reported[kind] = now
            opened.append({"kind": kind, "since": now, **info})
    for kind in list(track.reported):
        if kind not in active:
            del track.reported[kind]  # incident cleared; re-arm
            track.cleared.append(track.event_ids.pop(kind, ""))
    return opened


_WORKSPACE_OWNER = re.compile(r"/(?:workspace|gpfsspace|gpfs)[/-]([A-Za-z0-9_.-]+)/")


def _owner_from_cwd(cwd: str) -> str:
    """Pre-ACL sessions are owned by the workspace they live in (same rule as
    ownership._owner_from_path_for_user, without needing a request user)."""
    match = _WORKSPACE_OWNER.search(cwd.rstrip("/") + "/")
    return f"user:{match.group(1)}" if match else ""


def forget_missing(live_keys: set[str]) -> list[tuple[str, str]]:
    """Drop tracks for sessions that are gone; return their still-open events.

    Returns ``(owner, event_id)`` pairs so the caller can resolve the incident
    cards instead of leaving stale "Agent 出错了/卡住了" rows in the sidebar
    forever once the session disappears.
    """
    stale: list[tuple[str, str]] = []
    for key in list(_TRACKS):
        if key not in live_keys:
            track = _TRACKS.pop(key)
            for event_id in track.event_ids.values():
                if event_id:
                    stale.append((track.owner or "", event_id))
    return stale


def scan_once(now: float | None = None) -> int:
    """One pass over live sessions. Returns how many incidents were raised."""
    from .agents.discovery import discover_agent_sessions_cached
    from .agents.history import get_agent_history
    from .attention_events import append_event, set_item_state
    from ..core.state import global_activity
    from ..sessions.tmux_sessions import capture_tmux_session
    from ..ownership import get_session_owner, get_tmux_owner

    now = now or time.time()
    raised = 0
    live: set[str] = set()
    for session in discover_agent_sessions_cached():
        if session.get("pendingThread"):
            # A blank Codex/agy/hermes pane has no turn yet: its idle/busy
            # state is not a real incident and would spam error/stalled cards.
            continue
        sid = str(session.get("sessionId") or "")
        harness = str(session.get("harness") or session.get("kind") or "claude")
        pane_target = str(session.get("tmuxSession") or session.get("inTmux") or "")
        # Raw discovery carries no owner; resolve it the way filter_owned does.
        owner = str(session.get("ownerUserId") or "")
        if not owner and sid:
            record = get_session_owner(sid) or (get_tmux_owner(pane_target.split(":")[0]) if pane_target else None)
            owner = str((record or {}).get("user_id") or "")
        if not owner:
            owner = _owner_from_cwd(str(session.get("cwd") or ""))
        if not sid or not owner or not session.get("alive") or not pane_target:
            continue
        key = f"{harness}:{sid}"
        live.add(key)
        _TRACKS.setdefault(key, _Track(activity_since=now, progress_at=now)).owner = owner
        activity = global_activity.get(key) or "idle"
        pane_name = pane_target.split(":")[0]
        capture = capture_tmux_session(pane_name, 60)
        pane = capture.get("content") or "" if capture.get("success") else ""
        history = None
        if activity == "busy":
            try:
                history = (get_agent_history(sid, 30, 0, harness) or {}).get("messages") or []
            except Exception:  # noqa: BLE001 - a history miss must not stop the scan
                history = None
        recovering = None
        if harness == "claude" and recoverable_by_moss(pane):
            # Stay quiet while MOSS retries; speak up once it has given up.
            try:
                from .codex_recovery import claude_transient_recovery
                recovering = claude_transient_recovery.status_for(pane_name).get("status") != "exhausted"
            except Exception:  # noqa: BLE001
                recovering = True
        incidents = assess(key, activity=activity, message_count=int(session.get("messageCount") or 0),
                           pane=pane, history=history, now=now, recovering=recovering)
        title = str(session.get("_customName") or session.get("title") or session.get("cwdShort") or sid[:8])
        track = _TRACKS[key]
        # The problem went away on its own: take the card off the sidebar.
        for event_id in [e for e in track.cleared if e]:
            try:
                set_item_state(owner, event_id, resolved=True)
            except Exception:  # noqa: BLE001
                logger.warning("progress watchdog could not resolve %s", event_id, exc_info=True)
        track.cleared.clear()
        for incident in incidents:
            try:
                event, _created = append_event(
                    owner_id=owner, source="progress_watchdog",
                    source_event_id=f"{key}:{incident['kind']}:{int(incident['since'])}",
                    event_type=f"watchdog.{incident['kind']}",
                    reason="waiting_user" if incident["kind"] == "menu" else "failed",
                    evidence_level="observed",
                    global_session_id=str(session.get("globalSessionId") or ""), session_id=sid,
                    title=f"{title} · {incident['title']}", summary=incident["summary"],
                    payload={"harness": harness, "kind": incident["kind"], "tmuxSession": pane_target},
                )
                track.event_ids[incident["kind"]] = str((event or {}).get("event_id") or "")
                raised += 1
            except Exception:  # noqa: BLE001
                logger.warning("progress watchdog could not record %s for %s", incident["kind"], key, exc_info=True)
    stale = forget_missing(live)
    for stale_owner, event_id in stale:
        if not stale_owner:
            continue
        try:
            set_item_state(stale_owner, event_id, resolved=True)
        except Exception:  # noqa: BLE001
            logger.warning("progress watchdog could not resolve stale %s", event_id, exc_info=True)
    return raised


def reconcile_stale() -> int:
    """Resolve durable watchdog rows that have no active in-memory incident.

    Rows from earlier runs/restarts otherwise pile up forever and bury current
    incidents in the Attention API (which is ordered oldest-first).
    """
    from .attention_events import resolve_events, unresolved_events

    active_ids: dict[str, set[str]] = {}
    for track in _TRACKS.values():
        for event_id in track.event_ids.values():
            if event_id:
                active_ids.setdefault(track.owner, set()).add(event_id)
    resolved = 0
    try:
        stale_rows = unresolved_events("progress_watchdog")
    except Exception:  # noqa: BLE001
        return 0
    for row in stale_rows:
        owner = str(row.get("owner_id") or "")
        event_id = str(row.get("event_id") or "")
        if not owner or not event_id:
            continue
        if event_id in active_ids.get(owner, set()):
            continue
        try:
            resolved += resolve_events(owner, [event_id])
        except Exception:  # noqa: BLE001
            logger.warning("progress watchdog could not resolve stale %s", event_id, exc_info=True)
    return resolved


def enabled() -> bool:
    return os.environ.get("MOSS_PROGRESS_WATCHDOG", "1") != "0"


def describe_tracks() -> dict:
    """Debug view of what the watchdog currently believes."""
    return {key: {"activity": t.activity, "activityFor": round(time.time() - t.activity_since),
                  "noProgressFor": round(time.time() - t.progress_at), "open": sorted(t.reported)}
            for key, t in _TRACKS.items()}


if __name__ == "__main__":  # manual one-shot: python -m moss.services.progress_watchdog
    print(json.dumps({"raised": scan_once(), "tracks": describe_tracks()}, ensure_ascii=False, indent=2))
