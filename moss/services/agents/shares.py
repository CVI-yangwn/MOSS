"""Sharing sessions with other users and via share links."""

from __future__ import annotations

import os
import time

from ...agent_bridge import default_registry
from ...auth import CurrentUser
from ...ownership import (
    can_read_session,
    can_manage_session,
    create_session_share_link,
    get_session_share_link,
    grant_session_share,
    list_session_shares,
    revoke_session_share,
    session_share_key,
    update_session_share,
)
from .discovery import (
    _DISCOVERY_CACHE_LOCK,
    _SESSION_ID_CACHE,
    clear_agent_session_cache,
    get_agent_session,
)
from .history import get_agent_history
from .forks import fork_agent_session


def list_agent_session_shares(session_id: str, user: CurrentUser, harness: str | None = None) -> dict:
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if not can_read_session(meta, user):
        return {"success": False, "error": "Forbidden"}
    share_key = session_share_key(meta)
    return {"success": True, "sessionId": session_id, "shareKey": share_key, "shares": list_session_shares(share_key)}


def share_agent_session(
    session_id: str,
    user: CurrentUser,
    target_username: str,
    permission: str,
    harness: str | None = None,
    mode: str = "session",
) -> dict:
    mode = str(mode or "session").strip().lower()
    if mode not in {"session", "fork"}:
        return {"success": False, "error": "mode must be session or fork"}
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if not can_manage_session(meta, user):
        return {"success": False, "error": "Forbidden"}
    if mode == "fork":
        # Authorize creation before starting a process or writing any artifact.
        if not can_manage_session(meta, user):
            return {"success": False, "error": "Forbidden", "mode": mode, "sourceSessionId": session_id}
        return _share_agent_session_fork(meta, session_id, user, target_username, permission, harness)
    try:
        share_key = session_share_key(meta)
        grant = grant_session_share(share_key, target_username, permission, user)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    return {"success": True, "sessionId": session_id, "shareKey": share_key, "grant": grant, "shares": list_session_shares(share_key), "mode": "session", "sourceSessionId": session_id, "childSessionId": None}



def _share_agent_session_fork(meta, session_id, user, target_username, permission, harness):
    """Fork as the actor, grant only the new identity, roll back on grant failure.

    Snapshot ownership before creation, but restore only child-scoped entries:
    replacing the entire state file would erase unrelated concurrent changes.
    Files in cwd are intentionally shared, never deleted during rollback.
    """
    from ... import ownership
    import copy

    context = {"mode": "fork", "sourceSessionId": session_id, "childSessionId": None}
    if not str(target_username or "").strip():
        return {"success": False, "error": "username is required", **context}
    permission = str(permission or "read").strip().lower()
    if permission not in {"read", "write"}:
        return {"success": False, "error": "permission must be read or write", **context}
    snapshot = copy.deepcopy(ownership._load())
    try:
        child = fork_agent_session(user, session_id, harness)
    except Exception as exc:
        return {"success": False, "error": f"Fork failed: {exc}", **context}
    if not child.get("success"):
        return {**child, **context}
    child_id = str(child.get("sessionId") or "")
    child_harness = str(child.get("harness") or meta.get("harness") or harness or "")
    tmux_name = str(child.get("tmuxSession") or child.get("name") or "")
    # A successful fork must expose an independent identity, never the parent.
    context["childSessionId"] = child_id or None
    child_meta = {**child, "sessionId": child_id, "harness": child_harness,
                  "ownerUserId": user.user_id, "ownerUsername": user.username}
    share_key = session_share_key(child_meta)
    try:
        if not child_id or child_id == session_id:
            raise ValueError("Fork did not return an independent child session ID")
        grant = grant_session_share(share_key, target_username, permission, user)
        shares = list_session_shares(share_key)
    except Exception as exc:
        cleanup_errors = []
        # Kill by the verified creation result rather than discovery (which
        # may still be stale). Never fall back to the source session identity.
        try:
            if tmux_name and tmux_name != str(meta.get("tmuxSession") or meta.get("inTmux") or ""):
                from ...sessions.tmux_sessions import kill_tmux_session
                killed = kill_tmux_session(tmux_name)
                if not killed.get("success"):
                    cleanup_errors.append(killed.get("error") or "Failed to kill child tmux session")
            elif child_id and child_id != session_id:
                killed = default_registry.kill_session(child_id, child_harness).public()
                if not killed.get("success"):
                    cleanup_errors.append(killed.get("error") or "Failed to kill child")
        except Exception as cleanup_exc:
            cleanup_errors.append(str(cleanup_exc))
        try:
            with ownership._state_transaction():
                state = ownership._load()
                scopes = {"tmux": [tmux_name], "sessions": [child_id],
                          "session_shares": [share_key, child_id],
                          "hidden_sessions": [child_id], "session_names": [share_key, child_id]}
                for section, keys in scopes.items():
                    for key in keys:
                        if not key or key in {session_id, session_share_key(meta), str(meta.get("tmuxSession") or meta.get("inTmux") or "")}:
                            continue
                        if key in snapshot.get(section, {}):
                            state.setdefault(section, {})[key] = snapshot[section][key]
                        else:
                            state.setdefault(section, {}).pop(key, None)
                ownership._save(state)
            # Delete only an explicit conversion artifact returned by fork,
            # never cwd files or parent history.
            artifact = str(child.get("convertedJsonl") or "")
            if artifact and artifact != str(meta.get("jsonlPath") or ""):
                from ...agent_secrets import owner_harness_home
                home = os.path.realpath(owner_harness_home(user.user_id, child_harness))
                path = os.path.realpath(artifact)
                if os.path.commonpath([home, path]) == home and os.path.isfile(path):
                    os.unlink(path)
            clear_agent_session_cache()
            with _DISCOVERY_CACHE_LOCK:
                _SESSION_ID_CACHE.pop((child_harness, child_id), None)
        except Exception as cleanup_exc:
            cleanup_errors.append(str(cleanup_exc))
        return {"success": False, "error": f"Child share failed: {exc}", **context,
                "cleanedUp": not cleanup_errors, "cleanupErrors": cleanup_errors}
    return {"success": True, **context, "sessionId": child_id,
            "harness": child_harness, "shareKey": share_key, "grant": grant,
            "shares": shares, "fork": child, "filesIsolated": False}


def update_agent_session_share(
    session_id: str,
    user: CurrentUser,
    target_user_id: str,
    permission: str,
    harness: str | None = None,
) -> dict:
    """Change an existing share's role (read/write) without re-adding it.

    Mirrors ``share_agent_session``'s access check so anyone who can add a
    share can also edit one. Returns ``Share not found`` when the target is not
    currently shared, so the API can answer 404 instead of silently granting.
    """
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if not can_manage_session(meta, user):
        return {"success": False, "error": "Forbidden"}
    share_key = session_share_key(meta)
    try:
        grant = update_session_share(share_key, target_user_id, permission, user)
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    if grant is None:
        return {"success": False, "error": "Share not found"}
    return {"success": True, "sessionId": session_id, "shareKey": share_key, "grant": grant, "shares": list_session_shares(share_key)}


def unshare_agent_session(session_id: str, user: CurrentUser, target_user_id: str, harness: str | None = None) -> dict:
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if not can_manage_session(meta, user):
        return {"success": False, "error": "Forbidden"}
    share_key = session_share_key(meta)
    removed = revoke_session_share(share_key, target_user_id, session=meta)
    return {"success": True, "sessionId": session_id, "shareKey": share_key, "removed": removed, "shares": list_session_shares(share_key)}


def create_agent_session_share_link(
    session_id: str,
    user: CurrentUser,
    harness: str | None = None,
    frozen: bool = False,
    permission: str = "read",
) -> dict:
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if not can_manage_session(meta, user):
        return {"success": False, "error": "Forbidden"}
    effective_harness = meta.get("harness") or meta.get("kind") or harness or ""
    frozen_count = None
    if frozen:
        history = get_agent_history(session_id, 0, 0, effective_harness)
        if not history.get("success"):
            return {"success": False, "error": history.get("error") or "History unavailable"}
        frozen_count = len(history.get("messages") or [])
    try:
        link = create_session_share_link(
            session_share_key(meta),
            session_id,
            effective_harness,
            user,
            permission=permission,
            frozen=bool(frozen),
            frozen_message_count=frozen_count,
            frozen_at=int(time.time()) if frozen else None,
        )
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    return {"success": True, "link": link}


def get_agent_session_by_share_link(token: str) -> dict:
    link = get_session_share_link(token)
    if not link:
        return {"success": False, "error": "Share link not found"}
    meta = get_agent_session(link.get("sessionId") or "", link.get("harness") or None)
    if not meta:
        return {"success": False, "error": "Session not found"}
    item = dict(meta)
    item["shareLinkToken"] = link.get("token")
    item["shareFrozen"] = bool(link.get("frozen"))
    item["shareCreatedAt"] = link.get("createdAt")
    item["accessLevel"] = link.get("permission") or "read"
    item["sharedWithMe"] = True
    return {"success": True, "session": item, "link": link}


def get_agent_history_by_share_link(token: str, limit: int = 200, offset: int = 0) -> dict:
    link = get_session_share_link(token)
    if not link:
        return {"success": False, "error": "Share link not found"}
    session_id = link.get("sessionId") or ""
    harness = link.get("harness") or None
    if link.get("frozen"):
        frozen_count = max(0, int(link.get("frozenMessageCount") or 0))
        frozen_at = int(link.get("frozenAt") or link.get("createdAt") or 0)
        result = get_agent_history(session_id, 0, 0, harness)
        if not result.get("success"):
            return result
        messages = _messages_before_share_freeze(result.get("messages") or [], frozen_at, frozen_count)
        end = len(messages) - max(0, offset)
        if end < 0:
            end = 0
        start = max(0, end - max(0, limit)) if limit else 0
        result["messages"] = messages[start:end]
        result["hasMore"] = start > 0
        result["frozen"] = True
        result["frozenMessageCount"] = frozen_count
        return result
    result = get_agent_history(session_id, limit, offset, harness)
    if result.get("success"):
        result["frozen"] = False
    return result


def _messages_before_share_freeze(messages: list[dict], frozen_at: int, frozen_count: int) -> list[dict]:
    if not messages:
        return []
    if frozen_at:
        cutoff = frozen_at + 1
        filtered = []
        saw_timestamp = False
        for msg in messages:
            ts = _message_epoch_seconds(msg.get("timestamp"))
            if ts is None:
                filtered.append(msg)
                continue
            saw_timestamp = True
            if ts <= cutoff:
                filtered.append(msg)
        if saw_timestamp:
            return filtered
    return messages[:frozen_count] if frozen_count else []


def _message_epoch_seconds(value: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value / 1000 if value > 10_000_000_000 else value)
    text = str(value).strip()
    if not text:
        return None
    try:
        num = float(text)
        return num / 1000 if num > 10_000_000_000 else num
    except ValueError:
        pass
    try:
        from datetime import datetime

        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None
