"""Background activity monitoring, attention projection, and watchdog loops."""

import asyncio
import hashlib
import logging
import os
import re
import subprocess
import time
from datetime import datetime, timezone


from ..core.state import (
    global_activity,
    global_activity_bg,
    global_activity_completions,
    global_activity_detail,
    global_activity_lock,
    global_activity_started_at,
    global_activity_waiting_kind,
)
from ..event_bus import event_bus
from .completion_notifier import SOURCE_POLL, publish_completion
from .agents.discovery import discover_agent_sessions_cached
from .agents.history import get_agent_history
from .attention_events import append_event
from .sidecar_jobs import complete_latest_message, mark_latest_message_working
from ..sessions.pane_state import check_tmux_idle, check_tmux_waiting, is_tmux_pane_explicitly_busy
from ..session_status import codex_turn

IDLE_REMINDER_SECONDS = 12 * 60 * 60
_idle_reminder_keys: set[str] = set()
_WAITING_LABELS = {
    "ask_question": "在问你问题",
    "choice": "等你选择",
    "permission": "需要你授权",
    "plan": "等你确认计划",
    "trust": "等你确认信任目录",
    "confirm": "等你确认",
    "codex_permission": "需要你授权",
    "codex_trust": "等你确认信任目录",
    "dialog": "等你确认",
    "prompt": "等你确认",
    "resume": "等你选择",
}
# Panels (/model, /resume …) are opened by the user on purpose; no alert for them.
_NO_ALERT_KINDS = {"panel"}


def _pane_targets() -> dict[str, str]:
    """Map every tmux target alias to the one canonical ``session:win.pane`` it resolves to.

    Covers:
      - ``session:win.pane`` (exact pane)
      - ``%pane_id`` (used by AGY / Hermes)
      - ``session:win`` (active pane of that window, used by Claude)
      - ``session`` (active window's active pane, bare fallback)
    so duplicate cards referencing the same physical pane via different formats
    always collide in ``claimed``.
    """
    try:
        out = subprocess.run(
            ["tmux", "list-panes", "-a", "-F",
             "#{session_name}\t#{window_index}.#{pane_index}\t#{window_active}\t#{pane_active}\t#{pane_id}"],
            capture_output=True, text=True, timeout=3).stdout
    except (subprocess.TimeoutExpired, OSError):
        return {}
    targets: dict[str, str] = {}
    for line in out.splitlines():
        cols = line.split("\t")
        if len(cols) < 4:
            continue
        name, wp, win_active, pane_active = cols[:4]
        pane_id = cols[4].strip() if len(cols) >= 5 else ""
        full = f"{name}:{wp}"
        targets[full] = full
        if pane_id:
            targets[pane_id] = full
        if pane_active == "1":
            win_idx = wp.split(".", 1)[0]
            targets[f"{name}:{win_idx}"] = full
        if win_active == "1" and pane_active == "1":
            targets[name] = full
    return targets


_codex_paths: dict[str, tuple[float, str]] = {}
CODEX_STALE_TURN_SECONDS = 180
# A genuine turn end is announced within a few seconds of the final reply
# (measured 0-3s on real Claude/Codex completions). A reply older than this
# is not news: it is a stale turn re-surfacing after a restart, a dismissed
# prompt (waiting -> idle) or a redrawn pane, and must not raise an alert.
COMPLETION_FRESH_SECONDS = 180.0
# A completion that only the screen vouches for needs a real busy period behind it.
MIN_UNCORROBORATED_BUSY_SECONDS = 6.0


def _busy_long_enough(prev: str | None, started_at) -> bool:
    if prev != 'busy':
        return False
    began = _epoch(started_at)
    return began > 0 and (time.time() - began) >= MIN_UNCORROBORATED_BUSY_SECONDS
_last_monitor_error_log = 0.0


def _log_monitor_failure() -> None:
    """The monitor loop must survive any error, but never fail silently."""
    global _last_monitor_error_log
    now = time.monotonic()
    if now - _last_monitor_error_log > 60:
        _last_monitor_error_log = now
        logging.warning("global activity monitor pass failed", exc_info=True)


def _tmux_window_name(tmux_name: str, pane_id: str = "") -> str:
    """Name of the tmux window a session lives in ("" when it cannot be pinned down).

    A bare session name is ambiguous (it means whichever window is active), so
    only an exact ``session:window[.pane]`` target or a ``%pane`` id is resolved.
    """
    target = str(pane_id or "")
    if not target:
        raw = str(tmux_name or "")
        target = raw if ":" in raw else ""
    if not target:
        return ""
    try:
        out = subprocess.run(
            ["tmux", "display-message", "-p", "-t", target, "#{window_name}"],
            capture_output=True, text=True, timeout=2,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _completion_reply_age(turn: dict | None, tstate: dict | None, now: float) -> float | None:
    """Seconds since the reply that this completion would announce; None if unknown."""
    if turn and turn.get("completedAt"):
        ts = _epoch(turn["completedAt"])
    elif tstate and not tstate.get("noTranscript"):
        ts = float(tstate.get("lastTimestamp") or 0.0)
    else:
        return None
    return (now - ts) if ts > 0 else None


def _codex_rollout(s: dict, tmux_name: str) -> str:
    """Rollout of the Codex pane; a pane-addressed card does not carry it."""
    path = str(s.get("jsonlPath") or "")
    if path and os.path.isfile(path) and not str(s.get("sessionId") or "").startswith("tmux:"):
        return path
    now = time.monotonic()
    hit = _codex_paths.get(tmux_name)
    if hit and now - hit[0] < 20:
        return hit[1]
    from ..agent_bridge.harnesses.codex import CodexHarness
    linked = CodexHarness._linked_jsonl_session_for_tmux(tmux_name, exact=True) or {}
    path = str(linked.get("jsonlPath") or path)
    _codex_paths[tmux_name] = (now, path)
    return path


_announced_turns: dict[tuple[str, str], float] = {}
_announced_turn_fp: dict[str, str] = {}
_observed_turn_stamp: dict[str, tuple[str, int]] = {}


def _extract_msg_text(msg: dict) -> str:
    content = msg.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        texts = [
            str(p.get("text") or "").strip()
            for p in content
            if isinstance(p, dict) and p.get("type") in {"text", "input_text", "output_text"}
        ]
        joined = "\n".join(t for t in texts if t).strip()
        if joined:
            return joined
    parts = msg.get("parts") or []
    if isinstance(parts, list):
        texts = [str(p.get("text") or "").strip() for p in parts if isinstance(p, dict) and p.get("type") == "text"]
        return "\n".join(t for t in texts if t).strip()
    return ""


def _format_bg_detail(bg_count: int = 0, subagent_count: int = 0, compressing: bool = False) -> str:
    parts: list[str] = []
    if compressing:
        parts.append("Compressing context...")
    if subagent_count > 0:
        parts.append(f"{subagent_count} subagent(s) running")
    if bg_count > 0:
        parts.append(f"{bg_count} background task(s) running")
    return " · ".join(parts)


def session_background_activity(session: dict, sid: str, harness: str, tmux_name: str = "") -> dict:
    """Detect live background tasks / subagents / compression locks for any harness."""
    out = {"background": 0, "subagents": 0, "compressing": False, "detail": ""}
    if not sid:
        return out
    alive = bool(session.get("alive", True))
    pid = int(session.get("pid") or 0) if alive else 0
    try:
        if harness == "claude":
            jsonl = str(session.get("jsonlPath") or "")
            if not jsonl:
                from ..sessions.claude_history import get_jsonl_path
                jsonl = get_jsonl_path(sid, str(session.get("cwd") or "")) or ""
            if jsonl and os.path.isfile(jsonl):
                from ..background_tasks import list_background_tasks
                from ..subagents import list_subagents
                bg_rows = list_background_tasks(jsonl, alive=alive, pid=pid)
                sa_rows = list_subagents(jsonl, pid=pid) if alive else list_subagents(jsonl, pid=pid, alive=False)
                out["background"] = sum(
                    1 for r in bg_rows if r.get("status") == "running" and not r.get("isDaemon")
                )
                out["subagents"] = sum(1 for r in sa_rows if r.get("status") == "running")
        elif harness == "codex":
            if alive and not pid:
                from ..sessions.processes import resolve_codex_pid_for_tmux
                pid = resolve_codex_pid_for_tmux(str(session.get("tmuxPaneId") or tmux_name or ""))
            rollout = _codex_rollout(session, tmux_name) if tmux_name else str(session.get("jsonlPath") or "")
            if rollout and os.path.isfile(rollout):
                from ..background_tasks import list_codex_background, list_codex_subagents
                bg_rows = list_codex_background(rollout, alive=alive, pid=pid)
                sa_rows = list_codex_subagents(rollout, alive=alive)
                out["background"] = sum(
                    1 for r in bg_rows if r.get("status") == "running" and not r.get("isDaemon")
                )
                out["subagents"] = sum(1 for r in sa_rows if r.get("status") == "running")
        elif harness == "agy":
            jsonl = str(session.get("jsonlPath") or "")
            if jsonl and os.path.isfile(jsonl) and not sid.startswith("tmux:"):
                from ..background_tasks import list_agy_background, list_agy_subagents
                bg_rows = list_agy_background(jsonl, alive=alive, pid=pid)
                sa_rows = list_agy_subagents(jsonl, alive=alive)
                out["background"] = sum(
                    1 for r in bg_rows if r.get("status") == "running" and not r.get("isDaemon")
                )
                out["subagents"] = sum(1 for r in sa_rows if r.get("status") == "running")
        elif harness == "hermes":
            db_path = str(session.get("hermesDbPath") or "")
            if db_path and not sid.startswith("tmux:"):
                from ..agent_bridge.hermes import hermes_background_activity
                hb = hermes_background_activity(db_path, sid, pid=pid)
                out["background"] = int(hb.get("background") or 0)
                out["subagents"] = int(hb.get("subagents") or 0)
                out["compressing"] = bool(hb.get("compressing"))
    except Exception:  # noqa: BLE001
        pass
    out["detail"] = _format_bg_detail(out["background"], out["subagents"], out["compressing"])
    return out


_NON_TURN_USER_PREFIXES = (
    "<local-command-caveat>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "[Request interrupted by user",
    "This session is being continued from a previous conversation",
    "/clear —",
    "/compact —",
)
_LOCAL_SLASH_TAG_RE = re.compile(
    r"^\s*(?:"
    r"(?:<(?:command-name|command-message|command-args)>[\s\S]*?</(?:command-name|command-message|command-args)>\s*)+"
    r"|/(?:clear|compact|model|cost|status|config|doctor|memory|permissions|help|vim|login|logout|release-notes)(?:\s+[^\n]*)?"
    r")\s*$"
)


def _is_non_turn_user_text(text: str) -> bool:
    """True for local slash-command records or interrupt notices logged with role='user'."""
    stripped = str(text or "").strip()
    if not stripped:
        return False
    if any(stripped.startswith(p) for p in _NON_TURN_USER_PREFIXES):
        return True
    return bool(_LOCAL_SLASH_TAG_RE.match(stripped))


def _transcript_turn_state(sid: str, harness: str) -> dict | None:
    """Inspect recent transcript messages to verify a real new assistant reply finished."""
    if not sid or sid.startswith("tmux:"):
        return {"noTranscript": True}
    try:
        hist = get_agent_history(sid, 12, 0, harness or None)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(hist, dict) or not hist.get("success"):
        return None
    messages = hist.get("messages") or []
    if not isinstance(messages, list) or not messages:
        return {"running": False, "fp": "", "reply": "", "lastTimestamp": 0.0}
    tail_non_empty = [m for m in messages if isinstance(m, dict)]
    last_ts = max((_epoch(m.get("timestamp")) for m in tail_non_empty), default=0.0)
    # Check if the tail has an unresolved tool_use call (long-running tool still executing).
    if tail_non_empty:
        seen_result_ids: set[str] = set()
        saw_interrupt = False
        for m in reversed(tail_non_empty):
            r = str(m.get("role") or "")
            m_text = _extract_msg_text(m)
            if r == "user" and m_text.startswith("[Request interrupted by user"):
                saw_interrupt = True
                break
            if r == "tool_result" or m.get("isToolOutput"):
                tid = str(m.get("toolUseId") or m.get("tool_use_id") or "")
                if tid:
                    seen_result_ids.add(tid)
                continue
            if r == "assistant" and not saw_interrupt:
                parts = m.get("parts") or []
                tool_ids = [
                    str(p.get("id") or "")
                    for p in parts
                    if isinstance(p, dict) and p.get("type") == "tool_use"
                ]
                if tool_ids and any(not tid or tid not in seen_result_ids for tid in tool_ids):
                    return {"running": True, "fp": "", "reply": "", "lastTimestamp": last_ts}
            break
    last_role = ""
    reply = ""
    reply_id = ""
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("isToolOutput"):
            continue
        if msg.get("isCompactionSummary"):
            # A finished /compact closes the pre-compaction turn; do not look past
            # it and mistake an older user message for an unanswered live prompt.
            if not last_role:
                last_role = "assistant"
            continue
        role = str(msg.get("role") or "")
        text = _extract_msg_text(msg)
        if role == "user" and _is_non_turn_user_text(text):
            continue
        if not last_role and role in {"user", "assistant"}:
            last_role = role
        if not text:
            continue
        if role == "assistant" and not reply:
            reply = text
            reply_id = str(msg.get("id") or msg.get("uuid") or msg.get("timestamp") or "")
            break
    if last_role == "user":
        return {"running": True, "fp": "", "reply": "", "lastTimestamp": last_ts}
    if not reply:
        return {"running": False, "fp": "", "reply": "", "lastTimestamp": last_ts}
    fp = hashlib.sha256(f"{reply_id}:{reply[:500]}".encode("utf-8", errors="replace")).hexdigest()[:16]
    return {"running": False, "fp": fp, "reply": reply, "lastTimestamp": last_ts}


def _is_stale_non_running_pane(
    session: dict,
    sid: str,
    harness: str,
    now_ts: float,
    check_target: str = "",
    bg_active: bool = False,
) -> bool:
    """Guard against non-TUI/log panes (e.g. Jupyter traceback) staying permanently 'busy'."""
    if harness == "codex" or bg_active:
        return False
    agent_state = str(session.get("agentState") or "").lower()
    if agent_state in {"working", "tool_use", "initializing"}:
        return False
    if check_target and is_tmux_pane_explicitly_busy(check_target):
        return False
    last_act = _epoch(session.get("lastActivity") or session.get("updatedAt") or session.get("startedAt"))
    if not last_act or (now_ts - last_act) < 60:
        return False
    tstate = _transcript_turn_state(sid, harness)
    if tstate and tstate.get("running"):
        return False
    return True


_MAX_ANNOUNCED_TURN_FP = 2000


def _should_announce_transcript_completion(activity_key: str, tstate: dict | None) -> bool:
    """Read-only check: True only when transcript confirms a new, unannounced assistant reply."""
    if tstate is None:
        return False
    if tstate.get("noTranscript"):
        return True
    if tstate.get("running"):
        return False
    fp = str(tstate.get("fp") or "")
    if not fp:
        return False
    return _announced_turn_fp.get(activity_key) != fp


def _record_announced_turn_fp(activity_key: str, tstate: dict | None) -> None:
    """Persist announced turn fingerprint only after publish succeeds, with bounded size."""
    if not tstate or tstate.get("noTranscript"):
        return
    fp = str(tstate.get("fp") or "")
    if not fp:
        return
    _announced_turn_fp[activity_key] = fp
    while len(_announced_turn_fp) > _MAX_ANNOUNCED_TURN_FP:
        _announced_turn_fp.pop(next(iter(_announced_turn_fp)))


def _record_observed_stamp(activity_key: str, stamp: tuple[str, int]) -> None:
    _observed_turn_stamp[activity_key] = stamp
    while len(_observed_turn_stamp) > _MAX_ANNOUNCED_TURN_FP:
        _observed_turn_stamp.pop(next(iter(_observed_turn_stamp)))


def _resolve_event_owner(session: dict, sid: str, tmux_name: str) -> tuple[str | None, str | None]:
    owner_uid = session.get("ownerUserId") or None
    owner_name = session.get("ownerUsername") or None
    if owner_uid:
        return str(owner_uid), (str(owner_name) if owner_name else None)
    try:
        from ..ownership import get_session_owner, get_tmux_owner
        rec = (get_session_owner(sid) if sid else None) or (
            get_tmux_owner(str(tmux_name).split(":", 1)[0]) if tmux_name else None
        )
        if isinstance(rec, dict) and rec.get("user_id"):
            return str(rec["user_id"]), (str(rec["username"]) if rec.get("username") else None)
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _first_announcement(turn: dict | None) -> bool:
    """True once per finished Codex turn, however many cards point at its pane."""
    if not turn or not turn.get("completedAt"):
        return True
    key = (turn.get("path", ""), str(turn["completedAt"]))
    if key in _announced_turns:
        return False
    if len(_announced_turns) > 500:
        _announced_turns.clear()
    _announced_turns[key] = time.time()
    return True


def _codex_turn_state(s: dict, tmux_name: str, *, pane_explicitly_busy: bool = False) -> dict | None:
    path = _codex_rollout(s, tmux_name)
    turn = codex_turn(path)
    if turn:
        turn["path"] = path
    if turn and turn["running"] and not pane_explicitly_busy:
        try:
            if time.time() - os.path.getmtime(path) > CODEX_STALE_TURN_SECONDS:
                turn["running"] = False  # an aborted turn can leave no closing event
        except OSError:
            pass
    return turn


def _epoch(value) -> float:
    if isinstance(value, (int, float)):
        return float(value / 1000 if value > 10_000_000_000 else value)
    try:
        return datetime.fromisoformat(str(value or "").replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _assistant_summary(history: dict) -> str:
    for message in reversed(history.get("messages") or []):
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()[:20_000]
        parts = message.get("parts") or []
        text = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type") == "text").strip()
        if text:
            return text[:20_000]
    return ""


async def _project_transition(session: dict, previous: str | None, activity: str, now: float) -> None:
    sid = str(session.get("sessionId") or "")
    harness = str(session.get("harness") or session.get("kind") or "claude")
    owner_id = str(session.get("ownerUserId") or "")
    global_id = str(session.get("globalSessionId") or "")
    title = str(session.get("_customName") or session.get("title") or session.get("cwdShort") or sid[:8])
    if activity == "busy" and previous != "busy":
        await asyncio.to_thread(mark_latest_message_working, sid)

    # previous == "waiting" happens when a harness (pi in particular) sat in
    # waiting_for_input and then went straight to idle without a "busy"
    # transition in between - complete_latest_message only looks for a
    # 'working' row, so that command's status never left "waiting" and its
    # mailbox entry looked permanently stuck (the pi-session bug: waiting from
    # one turn, never followed by "done" from the next).
    if activity != "waiting" and previous == "waiting":
        try:
            from .attention_events import resolve_session_events
            if owner_id:
                await asyncio.to_thread(
                    resolve_session_events, owner_id, source="direct_message",
                    event_type="command.waiting", session_id=sid,
                )
        except Exception:  # noqa: BLE001
            pass
    if previous in {"busy", "background", "waiting"} and activity in {"idle", "waiting"} and previous != activity:
        history = await asyncio.to_thread(get_agent_history, sid, 10, 0, harness)
        summary = _assistant_summary(history) if history.get("success") else ""
        message = await asyncio.to_thread(
            complete_latest_message, sid, summary, status="waiting" if activity == "waiting" else "done",
        )
        if message:
            # Supersede earlier unresolved command rows for this session: the
            # mailbox is a per-session state, not an append-only log. Without
            # this, hundreds of old "command.idle/waiting" rows accumulate and
            # bury current attention items.
            try:
                from .attention_events import resolve_session_events
                await asyncio.to_thread(
                    resolve_session_events, message["owner_id"], source="direct_message",
                    event_type=f"command.{'waiting' if activity == 'waiting' else 'idle'}",
                    session_id=sid,
                )
            except Exception:  # noqa: BLE001
                pass
            await asyncio.to_thread(
                append_event, owner_id=message["owner_id"], source="direct_message",
                source_event_id=f"{message['request_id']}:{activity}", event_type=f"command.{activity}",
                reason="waiting_user" if activity == "waiting" else "succeeded_unread",
                evidence_level="observed", global_session_id=global_id, session_id=sid,
                title=title, summary=summary or ("Agent is waiting for your reply." if activity == "waiting" else "Agent finished the command."),
                payload={"requestId": message["request_id"], "messageId": message["message_id"],
                         "command": message["body"], "harness": harness},
            )

    last_activity = _epoch(session.get("lastActivity") or session.get("startedAt"))
    if activity == "idle" and owner_id and last_activity and now - last_activity >= IDLE_REMINDER_SECONDS:
        bucket = int((now - last_activity) // IDLE_REMINDER_SECONDS)
        reminder_key = f"{owner_id}:{harness}:{sid}:{bucket}"
        if reminder_key in _idle_reminder_keys:
            return
        try:
            from .attention_events import resolve_session_events
            await asyncio.to_thread(
                resolve_session_events, owner_id, source="idle_cleanup",
                event_type="session.idle_cleanup", session_id=sid,
            )
        except Exception:  # noqa: BLE001 - reminder pruning must not block the alert
            pass
        await asyncio.to_thread(
            append_event, owner_id=owner_id, source="idle_cleanup",
            source_event_id=f"{harness}:{sid}:{bucket}", event_type="session.idle_cleanup",
            reason="waiting_user", evidence_level="observed", global_session_id=global_id,
            session_id=sid, title=title, summary="This session has been idle for at least 12 hours. Keep it or kill it?",
            payload={"action": "kill_idle_session", "harness": harness, "idleHours": 12},
        )
        _idle_reminder_keys.add(reminder_key)


async def _prune_stale_idle_cleanup(sessions: list[dict]) -> None:
    """Resolve old session-scoped attention rows for sessions that are no longer live.

    Idle-cleanup reminders are re-issued in a new bucket every 12h and direct
    messages produce one row per command; without pruning old unresolved rows
    they pile up by the hundreds and bury current items in the inbox API.
    """
    alive = {
        f"{s.get('harness') or s.get('kind') or s.get('agentType') or 'claude'}:{s.get('sessionId') or ''}"
        for s in sessions if s.get("alive")
    }
    try:
        from .attention_events import resolve_events, unresolved_events
    except Exception:  # noqa: BLE001
        return
    for source in ("idle_cleanup", "direct_message"):
        try:
            rows = await asyncio.to_thread(unresolved_events, source)
        except Exception:  # noqa: BLE001
            continue
        stale_by_owner: dict[str, list[str]] = {}
        # Only the newest command row per live session is actionable; older
        # ones for the same session are superseded even if it is still alive.
        newest_by_session: dict[tuple[str, str], tuple[str, str]] = {}
        for row in rows:
            sid = str(row.get("session_id") or "")
            payload = row.get("payload") or {}
            harness = str(payload.get("harness") or "claude")
            owner = str(row.get("owner_id") or "")
            event_id = str(row.get("event_id") or "")
            if sid and f"{harness}:{sid}" in alive:
                if source == "direct_message":
                    key = (owner, sid)
                    prev = newest_by_session.get(key)
                    stamp = str(row.get("occurred_at") or "")
                    if prev is None or stamp >= prev[0]:
                        if prev is not None:
                            stale_by_owner.setdefault(owner, []).append(prev[1])
                        newest_by_session[key] = (stamp, event_id)
                    else:
                        stale_by_owner.setdefault(owner, []).append(event_id)
                continue
            # Dead session: a 12h idle reminder has no meaning any more. A
            # completed command may still be unread, but only keep the newest
            # row per session so old batches do not pile up.
            if source == "direct_message":
                key = (owner, sid)
                prev = newest_by_session.get(key)
                stamp = str(row.get("occurred_at") or "")
                if prev is None or stamp >= prev[0]:
                    if prev is not None:
                        stale_by_owner.setdefault(owner, []).append(prev[1])
                    newest_by_session[key] = (stamp, event_id)
                else:
                    stale_by_owner.setdefault(owner, []).append(event_id)
                continue
            stale_by_owner.setdefault(owner, []).append(event_id)
        for owner, ids in stale_by_owner.items():
            if owner and ids:
                try:
                    await asyncio.to_thread(resolve_events, owner, ids)
                except Exception:  # noqa: BLE001
                    pass


async def _attention_housekeeping_loop():
    """Periodically clear stale Attention rows (old idle reminders / watchdog)."""
    await asyncio.sleep(15)
    while True:
        try:
            sessions = await asyncio.to_thread(discover_agent_sessions_cached)
            await _prune_stale_idle_cleanup(sessions)
            from . import progress_watchdog
            await asyncio.to_thread(progress_watchdog.reconcile_stale)
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(300)


async def _global_activity_monitor():
    while True:
        await asyncio.sleep(3)
        try:
            # Cached discovery: this loop runs every 3s, and an uncached pass
            # walks every pane's process tree, so hitting the registry directly
            # kept a core busy and slowed down every user-facing request.
            sessions = await asyncio.to_thread(discover_agent_sessions_cached)
            panes = await asyncio.to_thread(_pane_targets)
            # Real session IDs and fully specified targets first, so a bare or
            # placeholder duplicate loses when claiming the same physical pane.
            sessions = sorted(
                sessions,
                key=lambda x: (
                    str(x.get("sessionId") or "").startswith("tmux:"),
                    ":" not in str(x.get("inTmux") or x.get("tmuxSession") or "") and not x.get("tmuxPaneId"),
                ),
            )
            claimed: set[str] = set()
            for s in sessions:
                sid = s.get("sessionId", "")
                harness = s.get("harness") or s.get("kind") or s.get("agentType") or "claude"
                activity_key = f"{harness}:{sid}"
                tmux_name = s.get("inTmux") or s.get("tmuxSession")
                if not tmux_name:
                    continue
                target_pane = str(s.get("tmuxPaneId") or "") if harness in {"agy", "hermes"} else ""
                check_target = target_pane or tmux_name
                canon = panes.get(target_pane) or panes.get(tmux_name) or target_pane or tmux_name
                duplicate = canon in claimed
                claimed.add(canon)
                waiting = await asyncio.to_thread(check_tmux_waiting, sid, check_target)
                if harness == "agy":
                    meta_waiting = s.get("waiting")
                    if isinstance(meta_waiting, dict) and meta_waiting.get("waiting") and not (waiting and waiting.get("waiting")):
                        waiting = {**meta_waiting, "alert": True}
                    agent_state = str(s.get("agentState") or "idle")
                    if agent_state in {"working", "tool_use", "initializing"}:
                        idle = False
                    else:
                        # Native agy panes started outside MOSS lack the statusLine
                        # callback so agentState stays "idle"; fall back to TUI
                        # busy/idle detection so busy->idle completion alerts fire.
                        idle = await asyncio.to_thread(check_tmux_idle, sid, check_target)
                elif harness == "hermes":
                    from ..agent_bridge.hermes import is_session_turn_active
                    db_path = str(s.get("hermesDbPath") or "")
                    if db_path and not sid.startswith("tmux:") and await asyncio.to_thread(is_session_turn_active, db_path, sid):
                        idle = False
                    elif str(s.get("agentState") or "") == "working":
                        idle = False
                    else:
                        idle = await asyncio.to_thread(check_tmux_idle, sid, check_target)
                else:
                    idle = await asyncio.to_thread(check_tmux_idle, sid, check_target)
                turn = None
                bg = await asyncio.to_thread(session_background_activity, s, sid, harness, tmux_name)
                bg_blocking_fg = bool(bg["compressing"])
                bg_detached = bool(bg["background"] or bg["subagents"])
                fg_idle = idle
                if harness == "codex":
                    codex_pane_busy = (not idle) and await asyncio.to_thread(is_tmux_pane_explicitly_busy, check_target)
                    turn = await asyncio.to_thread(_codex_turn_state, s, tmux_name, pane_explicitly_busy=codex_pane_busy)
                    if turn and turn["running"]:
                        fg_idle = False  # looks idle between two tool calls, or >180s deep thinking/tool run
                    elif turn and not turn["running"]:
                        # Main turn ended; foreground is idle unless context compression blocks it.
                        fg_idle = not bg_blocking_fg
                    elif turn is None:
                        # No rollout behind this pane (a pane misread as Codex, e.g. a
                        # log tail): never report foreground working unless explicitly busy.
                        fg_idle = not (codex_pane_busy or bg_blocking_fg)
                else:
                    if bg_blocking_fg:
                        fg_idle = False
                    elif not fg_idle:
                        if await asyncio.to_thread(
                            _is_stale_non_running_pane, s, sid, harness, time.time(), check_target, bg_blocking_fg
                        ):
                            fg_idle = True
                if waiting and waiting.get('waiting'):
                    activity = 'waiting'
                elif not fg_idle:
                    activity = 'busy'
                elif bg_detached:
                    activity = 'background'
                else:
                    activity = 'idle'
                prev = global_activity.get(activity_key)
                prev_started_at = global_activity_started_at.get(activity_key)
                cur_stamp = (str(s.get("lastActivity") or ""), int(s.get("messageCount") or 0))
                prev_stamp = _observed_turn_stamp.get(activity_key)
                if prev is None and activity == 'idle' and harness != 'codex' and activity_key not in _announced_turn_fp:
                    seed_state = await asyncio.to_thread(_transcript_turn_state, sid, harness)
                    if seed_state and seed_state.get("fp"):
                        _announced_turn_fp[activity_key] = seed_state["fp"]
                    _record_observed_stamp(activity_key, cur_stamp)
                    prev_stamp = cur_stamp
                if prev is None and harness == 'codex' and turn and turn.get("completedAt"):
                    # First sight of this pane after a (re)start: whatever turn it
                    # already finished is history, not a completion to announce.
                    _announced_turns.setdefault((turn.get("path", ""), str(turn["completedAt"])), time.time())
                global_activity[activity_key] = activity
                if activity in ('busy', 'background'):
                    if prev not in ('busy', 'background') or activity_key not in global_activity_started_at:
                        started_hint = (turn or {}).get("startedAt") or datetime.now(timezone.utc).isoformat()
                        global_activity_started_at[activity_key] = str(started_hint)
                    if bg["detail"]:
                        global_activity_detail[activity_key] = bg["detail"]
                    else:
                        global_activity_detail.pop(activity_key, None)
                    global_activity_bg[activity_key] = {
                        "background": int(bg["background"]),
                        "subagents": int(bg["subagents"]),
                    }
                else:
                    global_activity_detail.pop(activity_key, None)
                    global_activity_started_at.pop(activity_key, None)
                    global_activity_bg.pop(activity_key, None)
                if activity == 'waiting':
                    global_activity_waiting_kind[activity_key] = str(waiting.get('kind') or '')
                else:
                    global_activity_waiting_kind.pop(activity_key, None)
                owner_uid, owner_uname = _resolve_event_owner(s, sid, tmux_name)
                if owner_uid and not s.get("ownerUserId"):
                    s = {**s, "ownerUserId": owner_uid, "ownerUsername": owner_uname}
                await _project_transition(s, prev, activity, datetime.now(timezone.utc).timestamp())
                if not duplicate and activity == 'waiting' and prev != 'waiting' and (str(waiting.get('kind') or '') not in _NO_ALERT_KINDS or bool(waiting.get('alert'))):
                    await event_bus.publish({
                        "type": "session.waiting",
                        "sessionId": sid,
                        "localSessionId": s.get("localSessionId") or sid,
                        "globalSessionId": s.get("globalSessionId"),
                        "harness": harness,
                        "cwdShort": s.get("cwdShort", ""),
                        "tmuxSession": tmux_name,
                        "tmuxWindowName": await asyncio.to_thread(_tmux_window_name, tmux_name, str(s.get("tmuxPaneId") or "")),
                        "sessionName": s.get("customName") or s.get("name") or "",
                        "tmuxPaneId": s.get("tmuxPaneId", ""),
                        "waitingKind": str(waiting.get('kind') or ''),
                        "waitingLabel": _WAITING_LABELS.get(str(waiting.get('kind') or ''), "需要你确认"),
                        "ownerUserId": owner_uid,
                        "ownerUsername": owner_uname,
                        "fleetNodeId": s.get("fleetNodeId"),
                        "fleetNodeName": s.get("fleetNodeName"),
                    })
                settled = activity in {'idle', 'background'}
                is_tmux_placeholder = str(sid).startswith("tmux:")
                fast_idle_turn = (
                    turn is None
                    and not is_tmux_placeholder
                    and prev in {'idle', 'background'}
                    and settled
                    and prev_stamp is not None
                    and cur_stamp != prev_stamp
                )
                if settled:
                    _record_observed_stamp(activity_key, cur_stamp)
                completed_transition = (
                    (prev in {'busy', 'waiting'} and settled)
                    or (prev == 'background' and activity == 'idle')
                )
                # Codex without a real rollout (turn is None) has no verified
                # turn behind it; never announce a completion for it.
                codex_unverified = (harness == "codex" and turn is None)
                if (
                    not duplicate
                    and not s.get("pendingThread")
                    and not codex_unverified
                    and (completed_transition or fast_idle_turn)
                    and _first_announcement(turn)
                ):
                    tstate = None
                    if turn is None:
                        tstate = await asyncio.to_thread(_transcript_turn_state, sid, harness)
                        if tstate and tstate.get("running"):
                            # Hold 'busy' only during a genuinely fresh mid-turn gap
                            # (<15s since last transcript/session write); otherwise an
                            # interrupted turn at an idle prompt would oscillate forever.
                            recent_ts = max(
                                float(tstate.get("lastTimestamp") or 0.0),
                                _epoch(s.get("lastActivity") or s.get("updatedAt")),
                            )
                            if recent_ts > 0 and (time.time() - recent_ts) < 15.0:
                                global_activity[activity_key] = 'busy'
                                global_activity_started_at[activity_key] = (
                                    prev_started_at or datetime.now(timezone.utc).isoformat()
                                )
                            continue
                        if fast_idle_turn and activity_key not in _announced_turn_fp:
                            # First fast turn observed after restart: avoid announcing an old pre-restart reply.
                            reply_ts = float((tstate or {}).get("lastTimestamp") or 0.0)
                            if reply_ts > 0 and (time.time() - reply_ts) > 90.0:
                                _record_announced_turn_fp(activity_key, tstate)
                                continue
                        if not _should_announce_transcript_completion(activity_key, tstate):
                            continue
                        if tstate and tstate.get("noTranscript") and not _busy_long_enough(prev, prev_started_at):
                            # Nothing but the screen says this turn ended (a pane with
                            # no durable session id). A resize / redraw can blink the
                            # pane busy for one tick; only a sustained busy period that
                            # then settles counts as a finished turn.
                            logging.info(
                                "completion suppressed (uncorroborated, short busy): key=%s prev=%s",
                                activity_key, prev,
                            )
                            continue
                    via_background = prev == 'background' and activity == 'idle'
                    reply_age = _completion_reply_age(turn, tstate, time.time())
                    if not via_background and reply_age is not None and reply_age > COMPLETION_FRESH_SECONDS:
                        # No new reply behind this transition: do not alert, and
                        # remember the turn so it is not re-examined every tick.
                        logging.info(
                            "completion suppressed (stale reply): key=%s prev=%s activity=%s reply_age=%.0fs",
                            activity_key, prev, activity, reply_age,
                        )
                        if turn is None:
                            _record_announced_turn_fp(activity_key, tstate)
                        continue
                    window_name = await asyncio.to_thread(
                        _tmux_window_name, tmux_name, str(s.get("tmuxPaneId") or ""),
                    )
                    logging.info(
                        "poll completion candidate: key=%s window=%s prev=%s activity=%s fast_idle=%s reply_age=%s",
                        activity_key, window_name or tmux_name, prev, activity, fast_idle_turn,
                        "n/a" if reply_age is None else f"{reply_age:.0f}s",
                    )
                    event = {
                        "type": "session.completed",
                        "sessionId": sid,
                        "localSessionId": s.get("localSessionId") or sid,
                        "globalSessionId": s.get("globalSessionId"),
                        "harness": harness,
                        "cwd": s.get("cwd", ""),
                        "cwdShort": s.get("cwdShort", ""),
                        "tmuxSession": tmux_name,
                        "tmuxWindowName": window_name,
                        "sessionName": s.get("customName") or s.get("name") or "",
                        "tmuxPaneId": s.get("tmuxPaneId", ""),
                        "ownerUserId": owner_uid,
                        "ownerUsername": owner_uname,
                        "fleetNodeId": s.get("fleetNodeId"),
                        "fleetNodeName": s.get("fleetNodeName"),
                    }
                    if turn and turn["reply"]:
                        event["summary"] = turn["reply"][:400]
                    elif tstate and tstate.get("reply"):
                        event["summary"] = tstate["reply"][:400]
                    # Fallback path: the central notifier drops this when the
                    # session reports its own lifecycle via hooks (authoritative).
                    await publish_completion(event, source=SOURCE_POLL)
                    if turn is None:
                        _record_announced_turn_fp(activity_key, tstate)
        except Exception:
            _log_monitor_failure()


async def _progress_watchdog_loop():
    from . import progress_watchdog
    await asyncio.sleep(90)  # let discovery and activity state warm up first
    while True:
        try:
            raised = await asyncio.to_thread(progress_watchdog.scan_once)
            if raised:
                logging.info("progress watchdog raised %d incident(s)", raised)
        except Exception:  # noqa: BLE001
            logging.warning("progress watchdog pass failed", exc_info=True)
        await asyncio.sleep(progress_watchdog.INTERVAL_SECONDS)
