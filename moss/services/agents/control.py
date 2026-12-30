"""Creating, messaging, interrupting and killing agent sessions."""

from __future__ import annotations


from ...agent_bridge import AgentSessionCreate, default_registry
from ...auth import CurrentUser
from ...ownership import (
    can_manage_session,
    hide_session,
    mark_fork_family_member_ended,
    remove_session_from_all_groups,
    set_tmux_owner,
)
from .discovery import (
    _DISCOVERY_CACHE_LOCK,
    _SESSION_ID_CACHE,
    clear_agent_session_cache,
    get_agent_session,
    log,
)


def send_agent_message(session_id: str, message: str, harness: str | None = None) -> dict:
    result = default_registry.send_message(session_id, message, harness).public()
    # Sending changes activity, not session identity. Hard-invalidating here
    # used to trigger a complete Codex rollout/tmux/proc scan after virtually
    # every user turn. Runtime activity is updated independently, so retain the
    # identity cache until a real lifecycle operation clears it.
    return result


def interrupt_agent_session(session_id: str, harness: str | None = None) -> dict:
    return default_registry.interrupt(session_id, harness).public()


def kill_agent_session(session_id: str, user: CurrentUser, harness: str | None = None) -> dict:
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if not can_manage_session(meta, user):
        return {"success": False, "error": "Forbidden"}
    # A Claude transcript can remain discoverable after Claude 2.1 rolls the
    # live pane into a successor UUID (type=continued-in). Its stale metadata
    # PID may be the parent/daemon host for that successor. Never signal a
    # Claude card that has no authoritative tmux binding: deleting it means
    # hiding the history card, not risking the live successor process.
    if meta.get("harness") == "claude" and not (meta.get("tmuxSession") or meta.get("inTmux")):
        hide_session(session_id, user)
        try:
            cleanup = remove_session_from_all_groups(meta)
        except Exception:
            log.warning("group prune failed for hidden Claude history %s", session_id, exc_info=True)
            cleanup = {"removed": 0}
        clear_agent_session_cache()
        return {
            "success": True,
            "hidden": True,
            "killed": False,
            "historyOnly": True,
            "message": "Claude history card hidden; no live tmux binding was killed",
            "groupCleanup": cleanup,
        }
    result = default_registry.kill_session(session_id, meta.get("harness") or harness).public()
    if result.get("success") and meta.get("harness") == "codex":
        hide_session(session_id, user)
    if result.get("success"):
        # Lineage is durable even when a process ends. Preserve the family and
        # mark only this member ended before pruning its manual-group key.
        family_update = {"updated": 0}
        try:
            family_update = mark_fork_family_member_ended(meta)
        except Exception:
            log.warning("fork family update failed for killed session %s", session_id, exc_info=True)
        # A killed session must never remain a manual-group member. The UI may
        # still render a fork family beside surviving relatives, but that is a
        # derived view; the dead canonical key must be removed from durable
        # group membership so it cannot be selected and killed repeatedly.
        try:
            cleanup = remove_session_from_all_groups(meta)
            result["groupCleanup"] = cleanup
        except Exception:
            log.warning("group prune failed for killed session %s", session_id, exc_info=True)
        clear_agent_session_cache()
    return result


def create_agent_session(
    user: CurrentUser,
    name: str | None,
    work_dir: str,
    resume_id: str | None,
    dangerous: bool,
    agent_type: str,
    prompt: str | None = None,
    fork_id: str | None = None,
    fork_parent_id: str | None = None,
    headless: bool = False,
    manager_url: str = "",
    model: str | None = None,
    fork_source_jsonl_path: str | None = None,
    fork_source_session_id: str | None = None,
) -> dict:
    agent_type = (agent_type or "").strip().lower()
    if agent_type not in default_registry.names():
        return {"success": False, "error": f"Unsupported agent type: {agent_type}"}
    from ...agent_secrets import owner_has_credentials
    try:
        has_key = owner_has_credentials(user.user_id, agent_type)
    except Exception:  # noqa: BLE001 - never block a create on a probe error
        has_key = True
    if not has_key:
        return {
            "success": False,
            "code": "missing_credentials",
            "error": f"{user.username or user.user_id} has no API key for {agent_type}. "
                     "Add one in Settings → Agent API before starting a session.",
        }
    result = default_registry.create_session(
        agent_type,
        AgentSessionCreate(
            cwd=work_dir,
            name=name,
            resume_session_id=resume_id,
            dangerous=dangerous,
            owner_user_id=user.user_id,
            owner_username=user.username,
            prompt=prompt,
            fork_session_id=fork_id,
            fork_parent_session_id=fork_parent_id or fork_id,
            fork_source_jsonl_path=fork_source_jsonl_path,
            fork_source_session_id=fork_source_session_id,
            headless=headless,
            manager_url=manager_url,
            model=model,
        ),
    ).public()
    if result.get("success"):
        result["harness"] = agent_type
        result["agentType"] = agent_type
        set_tmux_owner(result.get("name", ""), user)
        clear_agent_session_cache()
        # Lifecycle creation already gives us a verified live identity. Seed it
        # immediately so status/history do not return 503 until discovery runs.
        session_id = str(result.get("sessionId") or "")
        tmux_name = str(result.get("tmuxSession") or result.get("name") or "")
        if session_id:
            created_meta = {
                **result,
                "sessionId": session_id,
                "harness": agent_type,
                "kind": agent_type,
                "cwd": work_dir,
                "tmuxSession": tmux_name,
                "inTmux": tmux_name,
                "alive": True,
                "ownerUserId": user.user_id,
                "ownerUsername": user.username,
            }
            with _DISCOVERY_CACHE_LOCK:
                _SESSION_ID_CACHE[(agent_type, session_id)] = created_meta
    return result
