"""Hot-switching the model of a live session."""

from __future__ import annotations

import os
import subprocess

from ...agent_secrets import clear_owner_config, get_owner_config, launch_env, set_owner_config
from ...auth import CurrentUser
from ...ownership import can_manage_session, can_write_session
from .discovery import clear_agent_session_cache, get_agent_session


def _headless_model_switch(session_id: str, harness: str, model: str) -> dict | None:
    """Switch the model of a headless (non-tmux) session by persisting the
    preference in its durable registry; applies on the next turn. Returns None
    when the session is not headless, so the caller can fall through."""
    try:
        if harness == "codex":
            from ...services import codex_headless
            if codex_headless.is_headless_session(session_id):
                if codex_headless.set_session_model(session_id, model):
                    return {"success": True, "sessionId": session_id, "harness": harness, "model": model,
                            "headless": True, "applies": "next_turn"}
                return {"success": False, "error": "headless codex session not found in registry"}
        elif harness == "claude":
            from ...services import claude_headless
            if claude_headless.is_headless_session(session_id):
                if claude_headless.set_session_model(session_id, model):
                    return {"success": True, "sessionId": session_id, "harness": harness, "model": model,
                            "headless": True, "applies": "next_turn"}
                return {"success": False, "error": "headless claude session not found in registry"}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"headless model switch failed: {exc}"}
    return None


def hot_switch_agent_model(
    session_id: str,
    user: CurrentUser,
    harness: str,
    model: str,
    provider: str = "",
    profile_name: str = "",
) -> dict:
    """Switch the active TUI model without replacing its process or context."""
    harness = (harness or "").strip().lower()
    model = (model or "").strip()
    if harness not in {"claude", "codex"}:
        return {"success": False, "error": "Unsupported harness"}
    if not model:
        return {"success": False, "error": "model is required"}

    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if (meta.get("harness") or meta.get("kind")) != harness:
        return {"success": False, "error": f"Session is not a {harness} harness"}
    if not can_manage_session(meta, user) and not can_write_session(meta, user):
        return {"success": False, "error": "Forbidden"}
    # Registry identity is authoritative: a headless session can still carry
    # a display tmux name despite having no actual pane.
    headless_result = _headless_model_switch(session_id, harness, model)
    if headless_result is not None:
        clear_agent_session_cache()
        return headless_result
    tmux_session = meta.get("tmuxSession") or meta.get("inTmux")
    if not tmux_session:
        return {"success": False, "error": "Session is not tmux-backed"}

    owner_user_id = meta.get("ownerUserId") or user.user_id
    old_config = get_owner_config(owner_user_id, harness)
    requested_provider = provider.strip()
    if harness == "codex" and requested_provider and requested_provider != str(old_config.get("provider") or "").strip():
        return {
            "success": False,
            "error": "Changing the Codex provider requires restart and resume",
            "requiresRestart": True,
            "requiredEndpoint": "model-switch",
            "sessionId": session_id,
            "harness": harness,
        }
    values = {"model": model}
    set_owner_config(owner_user_id, harness, values)
    launch_env(owner_user_id, harness, meta.get("cwd") or os.getcwd())
    model_env_key = {
        "claude": "ANTHROPIC_MODEL",
        "codex": "CODEX_MODEL",
    }[harness]
    try:
        subprocess.run(
            ["tmux", "set-environment", "-t", tmux_session, model_env_key, model],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        command = f"/model {model}"
        from ...sessions.tmux_input import send_tmux_prompt
        command_result = send_tmux_prompt(tmux_session, command)
    except Exception as exc:  # noqa: BLE001
        command_result = {"success": False, "error": str(exc)}
    if not command_result.get("success"):
        for key in values:
            if old_config.get(key):
                set_owner_config(owner_user_id, harness, {key: old_config[key]})
            else:
                clear_owner_config(owner_user_id, harness, key)
        launch_env(owner_user_id, harness, meta.get("cwd") or os.getcwd())
        return {"success": False, "error": command_result.get("error") or "Model command failed"}

    clear_agent_session_cache()
    return {
        "success": True,
        "sessionId": session_id,
        "tmuxSession": tmux_session,
        "harness": harness,
        "model": model,
        "provider": values.get("provider"),
        "appliedConfig": {"model": model, "has_api_key": bool(old_config.get("api_key"))},
        "command": command,
        "commandResult": command_result,
    }
