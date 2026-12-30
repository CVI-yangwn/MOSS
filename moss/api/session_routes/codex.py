"""Codex session routes."""

import asyncio
import hashlib
import subprocess
from fastapi import Query, Request
from fastapi.responses import JSONResponse

from ...auth import current_user
from ...ownership import (
    can_manage_session,
    can_read_session,
    can_write_session,
    filter_owned,
    hide_session,
)
from ...sessions.tmux_sessions import kill_tmux_session
from ...sessions.ids import _validate_session_id
from ...sessions.codex_discovery import (
    discover_codex_sessions,
    find_codex_tmux_for_session,
    get_codex_session_metadata,
)
from ...sessions.codex_history import parse_codex_history
from ...services.agents.discovery import list_agent_sessions as list_bridge_agent_sessions
from ...services.session_lifecycle_audit import audit_lifecycle
from .common import router


def _codex_pane_capture_history(target: dict) -> list[dict]:
    """Fallback history for orphan Codex sessions: capture tmux pane content."""
    tmux_name = target.get("inTmux")
    if not tmux_name:
        # No tmux pane — return what we know from history.jsonl
        last_msg = target.get("lastUserMessage", "")
        if last_msg:
            return [{
                "role": "user",
                "content": last_msg,
                "timestamp": target.get("lastActivity"),
                "uuid": hashlib.md5(f"orphan:user:{last_msg}".encode()).hexdigest(),
            }]
        return []

    # Capture pane content
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-pt", tmux_name, "-S", "-500"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return []
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []

    messages = []
    lines = result.stdout.split("\n")
    current_role = None
    current_text = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        # Codex TUI: user prompts start with "›"
        if stripped.startswith("›"):
            if current_role and current_text:
                text = "\n".join(current_text).strip()
                if text:
                    messages.append({
                        "role": current_role,
                        "content" if current_role == "user" else "parts": text if current_role == "user" else [{"type": "text", "text": text}],
                        "timestamp": target.get("lastActivity"),
                        "uuid": hashlib.md5(f"pane:{current_role}:{text[:200]}".encode()).hexdigest(),
                    })
            current_role = "user"
            current_text = [stripped[1:].strip()]
        elif stripped.startswith("•") or stripped.startswith("◦"):
            # Agent action line
            if current_role == "user" and current_text:
                text = "\n".join(current_text).strip()
                if text:
                    messages.append({
                        "role": "user",
                        "content": text,
                        "timestamp": target.get("lastActivity"),
                        "uuid": hashlib.md5(f"pane:user:{text[:200]}".encode()).hexdigest(),
                    })
                current_text = []
            current_role = "assistant"
            current_text.append(stripped)
        elif current_role:
            current_text.append(stripped)

    # Flush last
    if current_role and current_text:
        text = "\n".join(current_text).strip()
        if text:
            messages.append({
                "role": current_role,
                "content" if current_role == "user" else "parts": text if current_role == "user" else [{"type": "text", "text": text}],
                "timestamp": target.get("lastActivity"),
                "uuid": hashlib.md5(f"pane:{current_role}:{text[:200]}".encode()).hexdigest(),
            })

    return messages

@router.get("/api/codex/sessions")
async def list_codex_sessions_endpoint(
    request: Request,
    include_history: bool = Query(default=False),
    force_refresh: bool = Query(default=False),
):
    user = current_user(request)
    if force_refresh:
        sessions = await asyncio.to_thread(discover_codex_sessions, True)
        sessions = filter_owned(sessions, user, "agent")
    else:
        sessions = await asyncio.to_thread(list_bridge_agent_sessions, user, True, "codex")
    if not include_history:
        sessions = [s for s in sessions if s.get("alive") or s.get("inTmux") or s.get("messageCount", 0) > 0]
    return JSONResponse(sessions)


@router.get("/api/codex/sessions/{session_id}/history")
async def codex_history(session_id: str, request: Request, limit: int = Query(default=200, ge=0)):
    target = await asyncio.to_thread(get_codex_session_metadata, session_id)
    if not target:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_read_session(target, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    jsonl_path = target.get("jsonlPath", "")
    if jsonl_path:
        messages = await asyncio.to_thread(parse_codex_history, jsonl_path, limit)
    else:
        # Orphan session (no JSONL) — use tmux pane capture as fallback
        messages = await asyncio.to_thread(_codex_pane_capture_history, target)
    return JSONResponse({
        "sessionId": session_id,
        "cwd": target.get("cwd", ""),
        "messages": messages,
        "hasMore": len(messages) == limit if jsonl_path else False,
        "paneCapture": not bool(jsonl_path),
    })


@router.post("/api/codex/sessions/{session_id}/send")
async def codex_send_message(session_id: str, request: Request):
    """Send a message to a Codex session by finding its tmux pane server-side."""
    if not _validate_session_id(session_id):
        return JSONResponse({"success": False, "error": "Invalid session id"}, status_code=400)
    target = await asyncio.to_thread(get_codex_session_metadata, session_id)
    if not target:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    if not can_write_session(target, current_user(request)):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    body = await request.json()
    text = body.get("message", "").strip() or body.get("text", "").strip()
    if not text:
        return JSONResponse({"success": False, "error": "Empty message"}, status_code=400)
    text = ' '.join(text.split())

    def _find_and_send(text: str) -> dict:
        live = get_codex_session_metadata(session_id, force_refresh=True)
        target_name = (live or {}).get("tmuxPaneId") if live and live.get("alive") else None

        if not target_name:
            return {
                "success": False,
                "error": "No stable tmux pane is precisely mapped to this Codex session; refusing to send to avoid cross-session input.",
            }

        subprocess.run(
            ["tmux", "send-keys", "-t", target_name, "-l", text],
            capture_output=True, timeout=5, check=True,
        )
        import time as _time
        _time.sleep(0.15)
        subprocess.run(
            ["tmux", "send-keys", "-t", target_name, "Enter"],
            capture_output=True, timeout=5, check=True,
        )
        return {"success": True, "tmuxSession": target_name}

    try:
        result = await asyncio.to_thread(_find_and_send, text)
        return JSONResponse(result, status_code=200 if result["success"] else 400)
    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)


@router.delete("/api/codex/sessions/{session_id}")
async def delete_codex_session(session_id: str, request: Request):
    """Hide a Codex JSONL session from MOSS, killing tmux if mapped."""
    if not _validate_session_id(session_id):
        return JSONResponse({"success": False, "error": "Invalid session id"}, status_code=400)
    user = current_user(request)
    audit_lifecycle("delete-codex-start", user, request, sessionId=session_id)
    target = await asyncio.to_thread(get_codex_session_metadata, session_id, True)
    if not target:
        audit_lifecycle("delete-codex-finish", user, request, sessionId=session_id, success=False, error="Session not found")
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    if not can_manage_session(target, user):
        audit_lifecycle("delete-codex-finish", user, request, sessionId=session_id, success=False, error="Forbidden")
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)

    tmux_name = await asyncio.to_thread(find_codex_tmux_for_session, session_id)
    killed = None
    if tmux_name:
        if ":" in tmux_name:
            return JSONResponse({"success": False,
                                 "error": "Cannot close one Codex window with a session-wide stop"}, status_code=400)
        killed = await asyncio.to_thread(kill_tmux_session, tmux_name)
        if not killed.get("success"):
            audit_lifecycle("delete-codex-finish", user, request, sessionId=session_id, tmux=tmux_name, success=False, error=killed.get("error", "kill failed"))
            return JSONResponse(killed, status_code=400)

    await asyncio.to_thread(hide_session, session_id, user)
    discover_codex_sessions(force_refresh=True)
    audit_lifecycle("delete-codex-finish", user, request, sessionId=session_id, tmux=tmux_name, success=True, hidden=True)
    return JSONResponse({
        "success": True,
        "hidden": True,
        "tmuxSession": tmux_name,
        "killed": killed,
    })
