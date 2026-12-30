"""One place that says what a session can do in its current drive mode.

A session is driven either headless (``claude -p`` / ``codex exec`` / Pi RPC,
structured messages) or through a tmux TUI (keystrokes). The UI and MCP
callers used to infer abilities from scattered fields (``tmuxSession``,
``headless``, ``headlessRpc``); ``session_capabilities`` derives them once.

``attach_terminal`` is the reverse of ``headless_converter.convert_to_headless``:
it resumes a headless claude/codex conversation inside a tmux TUI, keeping the
same session id, so Remote / Keys become available when a human wants them.
"""

from __future__ import annotations

import logging
import threading

from .session_capabilities import _ATTACHABLE, drive_mode, session_capabilities

logger = logging.getLogger(__name__)

_ATTACH_LOCK = threading.Lock()


def _headless_module(harness: str):
    if harness == "claude":
        from . import claude_headless
        return claude_headless
    if harness == "codex":
        from . import codex_headless
        return codex_headless
    return None


def attach_terminal(session_id: str, harness: str | None, user) -> dict:
    """Resume a headless claude/codex session in a new tmux TUI.

    The headless marker is dropped only after nothing is running, and restored
    if the tmux launch fails, so a failed attach leaves the chat usable.
    """
    from ..auth import CurrentUser
    from ..ownership import can_manage_session, set_tmux_owner
    from ..sessions.tmux_launch import create_tmux_session
    from .agents.discovery import clear_agent_session_cache, get_agent_session

    with _ATTACH_LOCK:
        meta = get_agent_session(session_id, harness)
        if not meta:
            return {"success": False, "error": "Session not found"}
        if user is not None and not can_manage_session(meta, user):
            return {"success": False, "error": "Forbidden"}
        effective = str(meta.get("harness") or meta.get("kind") or harness or "").lower()
        module = _headless_module(effective)
        if module is None or not module.is_headless_session(session_id):
            return {"success": False, "error": f"Not a headless {effective or 'agent'} session"}
        if module.running_pid(session_id):
            return {"success": False, "code": "busy",
                    "error": "A turn is still running; wait for it or interrupt it first"}
        if effective == "claude" and module.queued_count(session_id):
            return {"success": False, "code": "busy", "error": "Queued messages are still pending"}

        headless_meta = module.headless_session_meta(session_id)
        owner_id = str(meta.get("ownerUserId") or headless_meta.get("owner") or getattr(user, "user_id", "") or "")
        owner_name = str(meta.get("ownerUsername") or owner_id.split(":", 1)[-1])
        owner = CurrentUser(owner_id, owner_name, True) if owner_id else user
        cwd = str(meta.get("cwd") or headless_meta.get("cwd") or "")

        module.forget_session(session_id)
        try:
            result = create_tmux_session(
                None, cwd, session_id, True, effective, owner_id, owner_name,
            )
        except Exception as exc:  # noqa: BLE001
            result = {"success": False, "error": str(exc)}
        if not result.get("success"):
            module.adopt_session(session_id, headless_meta)
            clear_agent_session_cache()
            return {"success": False, "error": result.get("error") or "tmux launch failed",
                    "sessionPreserved": True}
        if owner is not None:
            set_tmux_owner(result.get("name", ""), owner)
        clear_agent_session_cache()
        return {"success": True, "sessionId": session_id, "harness": effective,
                "tmuxSession": result.get("name", ""), "headless": False}
