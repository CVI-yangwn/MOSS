"""Resolving, creating and anchoring target sessions."""

from __future__ import annotations

import uuid
from typing import Any


def _resolve_or_create_target_session(
    *,
    target_harness: str,
    target_session_id: str,
    cwd: str,
    user,
    name_prefix: str,
    initial_prompt: str | None = None,
) -> dict[str, Any]:
    """Use an existing target session or spin up a fresh one via AgentBridge."""
    from ..agents.control import create_agent_session
    from ..agents.discovery import get_agent_session

    if target_session_id:
        meta = get_agent_session(target_session_id, target_harness or None)
        if not meta:
            return {"success": False, "error": f"Target session not found: {target_session_id}"}
        if not meta.get("alive"):
            return {"success": False, "error": f"Target session is not live: {target_session_id}"}
        return {"success": True, "meta": meta, "created": False}

    if not cwd:
        return {"success": False, "error": "cwd is required when creating a new target session"}
    created = create_agent_session(
        user,
        name=f"{name_prefix}-{target_harness}-{uuid.uuid4().hex[:5]}",
        work_dir=cwd,
        resume_id=None,
        dangerous=False,
        agent_type=target_harness,
        prompt=initial_prompt,
    )
    if not created.get("success"):
        return {"success": False, "error": str(created.get("error") or "Failed to create target session")}
    sid = str(created.get("sessionId") or created.get("localSessionId") or "")
    tmux = str(created.get("tmuxSession") or created.get("name") or "")
    pane_id = str(created.get("tmuxPaneId") or "")
    return {
        "success": True,
        "created": True,
        "meta": {
            "sessionId": sid or (f"tmux:{tmux}" if tmux else ""),
            "harness": target_harness,
            "tmuxSession": tmux,
            "tmuxPaneId": pane_id,
            "cwd": cwd,
            "alive": True,
        },
    }


def _resolve_live_anchor_sid(session_id: str, harness: str, pane_id: str = "", tmux_session: str = "") -> str:
    """Resolve a possibly stale or pending `tmux:*` session id to the live session id via dual anchors."""
    from ..agents.discovery import discover_agent_sessions_cached, get_agent_session

    if session_id and not session_id.startswith("tmux:"):
        meta = get_agent_session(session_id, harness or None)
        if meta and meta.get("alive"):
            return str(meta.get("localSessionId") or meta.get("sessionId") or session_id)
    if pane_id or tmux_session:
        for item in discover_agent_sessions_cached(harness or None):
            if not item.get("alive"):
                continue
            item_pane = str(item.get("tmuxPaneId") or "")
            item_tmux = str(item.get("tmuxSession") or item.get("inTmux") or "")
            if (pane_id and item_pane == pane_id) or (tmux_session and item_tmux and (item_tmux == tmux_session or item_tmux.startswith(tmux_session + ":") or tmux_session.startswith(item_tmux + ":"))):
                return str(item.get("localSessionId") or item.get("sessionId") or session_id)
    return session_id


def _anchor_matches(
    *,
    expected_sid: str,
    expected_pane: str,
    expected_tmux: str,
    event_sid: str,
    event_tmux: str,
    event_pane: str = "",
) -> bool:
    if expected_sid and event_sid and expected_sid == event_sid:
        return True
    if expected_pane and event_pane and expected_pane == event_pane:
        return True
    if expected_sid.startswith("tmux:") and expected_tmux and event_tmux and expected_tmux == event_tmux:
        return True
    if expected_tmux and event_tmux and expected_tmux == event_tmux and not expected_sid:
        return True
    return False
