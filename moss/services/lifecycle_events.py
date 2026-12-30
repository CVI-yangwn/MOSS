"""Agent lifecycle hook events (Claude Code / Codex ``Stop`` ...) -> notifications.

The hook script (scripts/hooks/moss_lifecycle_event.sh) forwards the CLI's own hook
payload plus the environment that identifies the pane (``TMUX_PANE``) and owner.
Here the pane is resolved to an exact ``session:window.pane`` and window name, so a
notification always says which window finished.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import subprocess

from .completion_notifier import SOURCE_HOOK, note_hook_seen, publish_completion

logger = logging.getLogger(__name__)

_KNOWN_HARNESSES = {"claude", "codex", "agy", "hermes"}
_SUMMARY_CHARS = 400


def tmux_pane_identity(pane_id: str) -> dict:
    """Resolve ``%pane`` to its session / window / pane coordinates ({} if gone)."""
    pane = str(pane_id or "").strip()
    if not pane.startswith("%") or not pane[1:].isdigit():
        return {}
    try:
        out = subprocess.run(
            ["tmux", "display-message", "-p", "-t", pane,
             "#{session_name}\t#{window_index}\t#{pane_index}\t#{window_name}\t#{pane_id}"],
            capture_output=True, text=True, timeout=2,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {}
    cols = out.stdout.rstrip("\n").split("\t") if out.returncode == 0 else []
    if len(cols) != 5:
        return {}
    session, window, index, window_name, pane_id = cols
    return {
        "tmuxSession": f"{session}:{window}.{index}",
        "tmuxWindowName": window_name,
        "tmuxPaneId": pane_id,
        "tmuxSessionName": session,
    }


def _harness(payload: dict) -> str:
    value = str(payload.get("harness") or "").strip().lower()
    return value if value in _KNOWN_HARNESSES else "claude"


def _session_id(payload: dict) -> str:
    # claude/codex: session_id / thread_id; agy: conversationId.
    for key in ("session_id", "sessionId", "thread_id", "threadId", "conversationId", "conversation_id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


# "The agent finished a turn", under each CLI's own name for it.
_TURN_END_EVENTS = {"Stop", "post_llm_call", "agent_end"}
# Stop reasons that mean the user aborted: that is not a completed task.
_ABORTED_REASONS = {"USER_CANCELED"}


def _field(payload: dict, *keys: str):
    """First non-empty value among ``keys`` at top level, then in Hermes' ``extra`` block."""
    extra = payload.get("extra") if isinstance(payload.get("extra"), dict) else {}
    for source in (payload, extra):
        for key in keys:
            value = source.get(key)
            if value not in (None, "", [], {}):
                return value
    return None


def _is_hermes_subagent(session_id: str) -> bool:
    """Hermes runs delegated subagents as their own sessions; only the parent is a window."""
    try:
        import sqlite3
        from ..agent_bridge.hermes import default_hermes_home
        db = default_hermes_home() / "state.db"
        if not db.is_file():
            return False
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
        try:
            row = con.execute("SELECT source FROM sessions WHERE id = ?", (session_id,)).fetchone()
        finally:
            con.close()
        return bool(row and str(row[0]) == "subagent")
    except Exception:  # noqa: BLE001 - best effort; an unknown session is announced
        return False


def _cwd(payload: dict) -> str:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        return cwd
    paths = payload.get("workspacePaths")
    if isinstance(paths, list) and paths and isinstance(paths[0], str):
        return paths[0]
    return ""


async def handle_lifecycle_hook(payload: dict) -> dict:
    """Process one hook delivery. Never raises for malformed input."""
    if not isinstance(payload, dict):
        return {"ok": False, "reason": "bad payload"}
    event_name = str(payload.get("hook_event_name") or payload.get("hookEventName") or payload.get("event") or "")
    harness = _harness(payload)
    sid = _session_id(payload)
    if not sid:
        return {"ok": False, "reason": "no session id"}
    if event_name not in _TURN_END_EVENTS:
        return {"ok": True, "event": event_name, "handled": False}
    if payload.get("stop_hook_active") or payload.get("continuationActive"):
        return {"ok": True, "event": event_name, "handled": False, "reason": "continuation"}
    if str(payload.get("terminationReason") or "") in _ABORTED_REASONS:
        return {"ok": True, "event": event_name, "handled": False, "reason": "aborted by user"}

    if harness == "hermes" and await asyncio.to_thread(_is_hermes_subagent, sid):
        return {"ok": True, "event": event_name, "handled": False, "reason": "hermes subagent"}
    pane = str(payload.get("tmux_pane") or "")
    identity = await asyncio.to_thread(tmux_pane_identity, pane)
    if not identity:
        # No pane: a headless / non-tmux run. Those have their own completion path.
        return {"ok": True, "event": event_name, "handled": False, "reason": "no tmux pane"}
    # Only silence the polling fallback once a real turn-end hook with a valid
    # tmux pane has arrived (non-turn hooks like SessionStart/PostToolUse must
    # not disable polling if Stop hooks are not active).
    note_hook_seen(harness, sid)

    # Clear foreground 'busy' immediately so UI stops showing "Responding..."
    # without waiting for the next activity monitor polling cycle.
    from ..core.state import (
        global_activity,
        global_activity_bg,
        global_activity_detail,
        global_activity_started_at,
    )
    activity_key = f"{harness}:{sid}"
    bg_info = global_activity_bg.get(activity_key) or {}
    if int(bg_info.get("background") or 0) > 0 or int(bg_info.get("subagents") or 0) > 0:
        global_activity[activity_key] = "background"
    else:
        global_activity[activity_key] = "idle"
        global_activity_detail.pop(activity_key, None)
        global_activity_started_at.pop(activity_key, None)

    last_message = _field(payload, "last_assistant_message", "assistant_response")
    summary = last_message.strip()[:_SUMMARY_CHARS] if isinstance(last_message, str) else ""
    cwd = _cwd(payload)
    owner_id = str(payload.get("owner_user_id") or "") or None
    owner_name = str(payload.get("owner_username") or "") or None
    if not owner_id:
        from .activity_monitor import _resolve_event_owner
        owner_id, owner_name = _resolve_event_owner({}, sid, identity["tmuxSession"])

    event = {
        "type": "session.completed",
        "sessionId": sid,
        "localSessionId": sid,
        "globalSessionId": f"local:{harness}:{sid}",
        "harness": harness,
        "cwd": cwd,
        "cwdShort": os.path.basename(cwd.rstrip("/")) or cwd,
        "tmuxSession": identity["tmuxSession"],
        "tmuxWindowName": identity["tmuxWindowName"],
        "tmuxPaneId": identity["tmuxPaneId"],
        "sessionName": "",
        "ownerUserId": owner_id,
        "ownerUsername": owner_name,
        "fleetNodeId": "local",
        "fleetNodeName": None,
    }
    error_text = payload.get("error")
    if str(payload.get("terminationReason") or "") == "ERROR" or (isinstance(error_text, str) and error_text.strip()):
        # The turn ended because it failed (provider/network error): say so instead of "done".
        event["outcome"] = "error"
        event["error"] = (error_text.strip() if isinstance(error_text, str) else "")[:300]
    if summary:
        event["summary"] = summary
    # Codex supplies a turn id; Claude does not, so fall back to the reply itself.
    turn_key = str(_field(payload, "turn_id", "turnId") or "")
    if not turn_key and summary:
        turn_key = hashlib.sha1(f"{payload.get('transcript_path', '')}|{summary}".encode()).hexdigest()[:16]
    published = await publish_completion(event, source=SOURCE_HOOK, turn_key=turn_key)
    return {"ok": True, "event": event_name, "handled": True, "published": bool(published),
            "window": identity["tmuxWindowName"]}
