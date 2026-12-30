"""Claude session routes: list, claim, history, send, create, delete."""

import asyncio
import os
from fastapi import Query, Request
from fastapi.responses import JSONResponse

from ...auth import current_user
from ...ownership import (
    can_manage_session,
    can_read_session,
    can_write_session,
    filter_owned,
    set_tmux_owner,
    claim_agent_session,
)
from ...sessions.claude_discovery import (
    discover_sessions,
    get_session_metadata,
    kill_session,
    _find_session_tmux_pane,
)
from ...sessions.claude_history import parse_history
from ...sessions.tmux_launch import create_tmux_session
from ...sessions.ids import _validate_session_id
from ...sessions.tmux_input import send_terminal_input, send_terminal_keys
from ...sessions.codex_discovery import get_codex_session_metadata
from ...claude_bridge import stream_claude_response, get_session_lock
from ...core.state import background_tasks, tmux_queue_add, ensure_tmux_processor
from ...services.agents.discovery import (
    get_agent_session,
    list_agent_sessions as list_bridge_agent_sessions,
)
from ...services.agents.history import get_agent_history
from ...services.session_lifecycle_audit import audit_lifecycle
from .common import _session_owner, log, router


@router.get("/api/sessions")
async def list_sessions(request: Request, include_codex: bool = Query(default=True)):
    user = current_user(request)
    if include_codex:
        return JSONResponse(await asyncio.to_thread(list_bridge_agent_sessions, user, True, None))
    sessions = await asyncio.to_thread(discover_sessions)
    return JSONResponse(filter_owned(sessions, user, "agent"))


@router.post("/api/sessions/{session_id}/claim")
async def claim_session(session_id: str, request: Request):
    if not _validate_session_id(session_id):
        return JSONResponse({"ok": False, "error": "Invalid session ID"}, status_code=400)
    meta = await asyncio.to_thread(get_session_metadata, session_id)
    if not meta:
        meta = await asyncio.to_thread(get_codex_session_metadata, session_id, True)
    if not meta:
        from ...services.agents.discovery import get_agent_session
        meta = await asyncio.to_thread(get_agent_session, session_id)
    if not meta:
        return JSONResponse({"ok": False, "error": "Session not found"}, status_code=404)
    user = current_user(request)
    ok, error = await asyncio.to_thread(claim_agent_session, meta, user)
    if not ok:
        return JSONResponse({"ok": False, "error": error}, status_code=409)
    return JSONResponse({
        "ok": True,
        "sessionId": session_id,
        "ownerUserId": user.user_id,
        "ownerUsername": user.username,
    })


@router.get("/api/sessions/{session_id}/debug")
async def debug_session(session_id: str, request: Request):
    """Diagnostic endpoint: shows why a session can/cannot be entered."""
    if not _validate_session_id(session_id):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)
    meta = await asyncio.to_thread(get_session_metadata, session_id)
    if meta and not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    pane, pid = await asyncio.to_thread(_find_session_tmux_pane, session_id)
    result = {
        "sessionId": session_id,
        "metadata": meta,
        "tmux_pane": pane,
        "tmux_pid": pid,
        "can_enter": pane is not None,
    }
    if not pane and meta:
        meta_pid = meta.get('pid', 0)
        result["hint"] = (
            f"PID {meta_pid} alive={os.path.exists(f'/proc/{meta_pid}')}, "
            f"cwd={meta.get('cwd')}"
        )
    return JSONResponse(result)


@router.get("/api/sessions/{session_id}/history")
async def get_history(
    session_id: str,
    request: Request,
    limit: int = Query(default=200, ge=0),
    offset: int = Query(default=0, ge=0),
):
    if not _validate_session_id(session_id):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)
    meta = await asyncio.to_thread(get_session_metadata, session_id)
    if not meta:
        bridge_meta = await asyncio.to_thread(get_agent_session, session_id, None)
        if not bridge_meta:
            return JSONResponse({"error": "Session not found"}, status_code=404)
        if not can_read_session(bridge_meta, current_user(request)):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        result = await asyncio.to_thread(get_agent_history, session_id, limit, offset, None)
        if not result.get("success"):
            return JSONResponse({"error": result.get("error") or "History not found"}, status_code=404)
        return JSONResponse(result)
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    cwd = meta.get("cwd", os.path.expanduser("~"))
    messages = await asyncio.to_thread(parse_history, session_id, cwd, limit, offset)
    return JSONResponse({
        "sessionId": session_id,
        "cwd": cwd,
        "messages": messages,
        "hasMore": len(messages) == limit,
    })


@router.post("/api/sessions/{session_id}/send")
async def send_message(session_id: str, request: Request):
    if not _validate_session_id(session_id):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)
    body = await request.json()
    message = body.get("message", "").strip()
    if not message:
        return JSONResponse({"error": "Empty message"}, status_code=400)

    meta = await asyncio.to_thread(get_session_metadata, session_id)
    if not meta:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_write_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)

    tmux_pane, _ = await asyncio.to_thread(_find_session_tmux_pane, session_id)
    if tmux_pane:
        cwd_short = os.path.basename(meta.get("cwd", ""))
        from ...sessions.pane_state import check_tmux_idle
        entry = tmux_queue_add(session_id, message, cwd_short)
        ensure_tmux_processor(session_id, cwd_short, check_tmux_idle, send_terminal_input)
        return JSONResponse({"status": "queued", "message": message[:100], "method": "tmux", "queueId": entry["id"]})

    cwd = meta.get("cwd", os.path.expanduser("~"))
    lock = get_session_lock(session_id)

    async def run_in_background():
        try:
            async with lock:
                async for _ in stream_claude_response(message=message, session_id=session_id, cwd=cwd):
                    pass
        except Exception as e:
            log.error("Background send for %s failed: %s", session_id[:8], e)

    task = asyncio.create_task(run_in_background())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)
    return JSONResponse({"status": "queued", "message": message[:100]})


def _agent_tmux_target(session_id: str) -> str | None:
    """tmux target of a non-Claude agent session (Codex and other pane-driven harnesses).

    Claude resolves its pane through the session registry; the others prefer
    their discovered stable pane/window id over a mutable name/index.
    """
    from ...services.agents.discovery import get_cached_agent_session
    meta = get_cached_agent_session(session_id)
    if meta and str(meta.get("harness") or meta.get("kind")) == "agy":
        from ...agent_bridge.agy import AgyHarness
        live = AgyHarness()._live_session(str(meta.get("localSessionId") or session_id))
        return live.raw["tmuxPaneId"] if live else None
    if meta and str(meta.get("harness") or meta.get("kind")) == "hermes":
        from ...agent_bridge.hermes import HermesHarness
        live = HermesHarness()._live_session(str(meta.get("localSessionId") or session_id))
        return live.raw["tmuxPaneId"] if live else None
    if meta and str(meta.get("harness") or meta.get("kind") or "claude") != "claude" and meta.get("alive"):
        return str(meta.get("tmuxPaneId") or meta.get("tmuxWindowId")
                   or meta.get("tmuxSession") or meta.get("inTmux") or "") or None
    return None


@router.post("/api/sessions/{session_id}/input")
async def terminal_input(session_id: str, request: Request):
    from ...services.agents.discovery import get_cached_agent_session
    known = await asyncio.to_thread(get_cached_agent_session, session_id)
    native_agy = (request.query_params.get("harness") == "agy"
                  or session_id.startswith("tmux:agy:")
                  or known and (known.get("harness") or known.get("kind")) == "agy")
    native_hermes = (request.query_params.get("harness") == "hermes"
                     or session_id.startswith("tmux:hermes:")
                     or known and (known.get("harness") or known.get("kind")) == "hermes")
    if native_agy:
        from ...agent_bridge.agy import AgyHarness
        local_id = str((known or {}).get("localSessionId") or session_id)
        native = await asyncio.to_thread(AgyHarness()._live_session, local_id)
        if not native:
            return JSONResponse({"error": "Agy conversation is no longer active in this pane"}, status_code=409)
        pane_target, meta = native.raw["tmuxPaneId"], native.public()
    elif native_hermes:
        from ...agent_bridge.hermes import HermesHarness
        local_id = str((known or {}).get("localSessionId") or session_id)
        native = await asyncio.to_thread(HermesHarness()._live_session, local_id)
        if not native:
            return JSONResponse({"error": "Hermes conversation is no longer active in this pane"}, status_code=409)
        pane_target, meta = native.raw["tmuxPaneId"], native.public()
    else:
        pane_target = await asyncio.to_thread(_agent_tmux_target, session_id)
        if not _validate_session_id(session_id) and not pane_target:
            return JSONResponse({"error": "Invalid session ID"}, status_code=400)
        meta = known if pane_target else await asyncio.to_thread(get_session_metadata, session_id)
    if meta and not can_write_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    body = await request.json()
    keys = body.get("keys")
    if keys and isinstance(keys, list):
        result = await asyncio.to_thread(send_terminal_keys, session_id, keys, pane_target)
        return JSONResponse(result, status_code=200 if result["success"] else 400)
    text = body.get("text", "")
    if not text:
        return JSONResponse({"error": "Empty text"}, status_code=400)
    raw = body.get("raw", False)
    if pane_target:
        from ...sessions.tmux_input import _tmux_send
        result = await asyncio.to_thread(_tmux_send, pane_target, text, bool(raw))
    else:
        result = await asyncio.to_thread(send_terminal_input, session_id, text, raw)
    return JSONResponse(result, status_code=200 if result["success"] else 400)


@router.post("/api/sessions/{session_id}/archive-history")
async def archive_history(session_id: str, request: Request):
    """One-click: bundle the session's full history and upload it to BOS.

    Preserves agent history (main transcript + subagents + file-history +
    session-env) durably, independent of the live session or its owner home.
    """
    if not _validate_session_id(session_id):
        return JSONResponse({"ok": False, "error": "Invalid session ID"}, status_code=400)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    harness = str(body.get("harness") or "claude").strip().lower()
    if harness != "claude":
        return JSONResponse({"ok": False, "error": "history archive supports claude sessions only"}, status_code=400)

    user = current_user(request)
    # Best-effort metadata to resolve the owning home; falls back to the caller's
    # own home when a dead session has no discoverable metadata.
    meta = await asyncio.to_thread(get_session_metadata, session_id) or {}
    if meta and not can_write_session(meta, user):
        return JSONResponse({"ok": False, "error": "Forbidden"}, status_code=403)
    owner_user_id, _owner_username = _session_owner(meta, user)

    # Packing + upload runs off-thread; return a jobId the UI polls so the click
    # is instant instead of blocking for several seconds.
    from ...services.history_archive import start_archive_job
    job_id = await asyncio.to_thread(start_archive_job, session_id, owner_user_id, harness)
    return JSONResponse({"ok": True, "started": True, "jobId": job_id})


@router.get("/api/sessions/{session_id}/archive-history/status")
async def archive_history_status(session_id: str, request: Request):
    job_id = request.query_params.get("jobId") or ""
    if not job_id:
        return JSONResponse({"ok": False, "error": "jobId required"}, status_code=400)
    from ...services.history_archive import get_archive_job
    job = get_archive_job(job_id)
    if not job:
        return JSONResponse({"ok": False, "error": "job not found"}, status_code=404)
    status = job.get("status")
    if status == "running":
        return JSONResponse({"ok": True, "status": "running"})
    result = job.get("result") or {}
    return JSONResponse({"ok": bool(result.get("ok")), "status": status, **result})


@router.post("/api/sessions")
async def create_session(request: Request):
    body = await request.json()
    name = body.get("name", "").strip() or None
    work_dir = body.get("workDir", "").strip()
    resume_id = body.get("resumeSessionId")
    prompt = body.get("prompt") or body.get("initialPrompt")
    dangerous = body.get("dangerousMode", False)
    agent_type = body.get("agentType", "claude")
    if agent_type not in ("claude", "codex", "agy", "hermes"):
        return JSONResponse({"error": "agentType must be 'claude', 'codex', 'agy', or 'hermes'"}, status_code=400)
    if not work_dir:
        return JSONResponse({"error": "workDir is required"}, status_code=400)
    user = current_user(request)
    result = await asyncio.to_thread(
        create_tmux_session,
        name, work_dir, resume_id, dangerous, agent_type,
        user.user_id, user.username,
        prompt,
        manager_url=str(request.base_url).rstrip("/"),
    )
    if result.get("success"):
        await asyncio.to_thread(set_tmux_owner, result.get("name", ""), user)
        if resume_id and agent_type in ("claude", "codex", "agy", "hermes"):
            result["resumeSessionId"] = resume_id
            result["sessionId"] = resume_id
            result["agentType"] = agent_type
    return JSONResponse(result, status_code=200 if result["success"] else 400)


@router.delete("/api/sessions/{session_id}")
async def delete_session(session_id: str, request: Request):
    user = current_user(request)
    meta = await asyncio.to_thread(get_session_metadata, session_id)
    if meta and not can_manage_session(meta, user):
        audit_lifecycle("delete-session", user, request, sessionId=session_id, success=False, error="Forbidden")
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(kill_session, session_id)
    audit_lifecycle("delete-session", user, request, sessionId=session_id, success=bool(result.get("success")), error=result.get("error", ""))
    return JSONResponse(result, status_code=200 if result["success"] else 400)
