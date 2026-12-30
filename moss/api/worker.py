"""Stable worker contract consumed by MOSS controllers."""

from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from ..agent_bridge import default_registry
from ..auth import COOKIE_NAME, CurrentUser, current_user, parse_cookie
from ..event_bus import event_bus
from ..fleet import fleet_runtime
from ..ownership import can_read_session, can_write_session, owns_tmux
from ..sessions.tmux_sessions import capture_tmux_session
from ..services.agents.control import (
    create_agent_session,
    interrupt_agent_session,
    kill_agent_session,
    send_agent_message,
)
from ..services.agents.history import get_agent_history
from ..services.agents.discovery import get_agent_session, get_agent_status, list_agent_sessions


router = APIRouter()


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _with_node(session: dict) -> dict:
    session = dict(session)
    node_id = fleet_runtime.config.node_id
    node_name = fleet_runtime.config.node_name
    session["fleetNodeId"] = node_id
    session["fleetNodeName"] = node_name
    local_id = session.get("localSessionId") or session.get("sessionId") or ""
    harness = session.get("harness") or session.get("kind") or "claude"
    session["globalSessionId"] = f"{node_id}:{harness}:{local_id}"
    return session


def _event_visible(event: dict, user) -> bool:
    owner = event.get("ownerUserId")
    return bool(user.is_admin or not owner or owner == user.user_id or owner == "user:shared")


def _ws_user(websocket: WebSocket) -> CurrentUser:
    user = parse_cookie(websocket.cookies.get(COOKIE_NAME))
    if user:
        return user
    username = websocket.query_params.get("user", "").strip()
    if username:
        return CurrentUser(user_id=f"user:{username.lower()}", username=username, authenticated=True)
    fallback = "shared"
    return CurrentUser(user_id=f"user:{fallback}", username=fallback, authenticated=False)


@router.get("/worker/v1/health")
async def health():
    # Lightweight liveness: skip nvidia-smi / GPU probing entirely (can hang under
    # GPU contention). GPU/CPU/disk detail is available via /api/route/nodes.
    return JSONResponse({"ok": True, "node": fleet_runtime.local_record(include_gpu=False)})


@router.get("/worker/v1/capabilities")
async def capabilities():
    return JSONResponse({
        "node_id": fleet_runtime.config.node_id,
        "harnesses": default_registry.capabilities(),
    })


@router.websocket("/worker/v1/events/ws")
async def events_ws(websocket: WebSocket):
    user = _ws_user(websocket)
    replay_since = float(websocket.query_params.get("since", "0") or 0)
    await websocket.accept()
    queue = await event_bus.subscribe(replay_since=replay_since)
    try:
        await websocket.send_json({"type": "hello", "node": fleet_runtime.local_record()})
        while True:
            event = await queue.get()
            if not _event_visible(event, user):
                continue
            item = dict(event)
            item.setdefault("fleetNodeId", fleet_runtime.config.node_id)
            item.setdefault("fleetNodeName", fleet_runtime.config.node_name)
            await websocket.send_json(item)
    except WebSocketDisconnect:
        pass
    finally:
        await event_bus.unsubscribe(queue)


@router.get("/worker/v1/events")
async def events(request: Request, since: float = Query(default=0), limit: int = Query(default=200, ge=0, le=1000)):
    user = current_user(request)
    # Snapshot the server clock before reading the buffer: clients initialize
    # their replay cursor from it instead of trusting a possibly skewed browser
    # clock, and use it to drop stale events replayed after a long gap.
    server_now = time.time()
    items = await event_bus.recent(since=since, limit=limit)
    visible = []
    for event in items:
        if not _event_visible(event, user):
            continue
        item = dict(event)
        item.setdefault("fleetNodeId", fleet_runtime.config.node_id)
        item.setdefault("fleetNodeName", fleet_runtime.config.node_name)
        visible.append(item)
    return JSONResponse(visible, headers={"X-Server-Time": f"{server_now:.6f}"})


@router.get("/worker/v1/sessions")
async def sessions(request: Request, include_dead: bool = Query(default=False), harness: str = Query(default="")):
    items = await asyncio.to_thread(
        list_agent_sessions,
        current_user(request),
        include_dead,
        harness.strip() or None,
    )
    return JSONResponse([_with_node(item) for item in items])


@router.post("/worker/v1/sessions")
async def create(request: Request):
    body = await _json_body(request)
    harness = body.get("harness") or body.get("agentType") or "claude"
    result = await asyncio.to_thread(
        create_agent_session,
        current_user(request),
        body.get("name", "").strip() or None,
        body.get("workDir", body.get("cwd", "")).strip(),
        body.get("resumeSessionId"),
        bool(body.get("dangerousMode", False)),
        harness,
    )
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.get("/worker/v1/sessions/{session_id}")
async def get_session(session_id: str, request: Request, harness: str = Query(default="")):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness.strip() or None)
    if not meta:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    return JSONResponse(_with_node(meta))


@router.get("/worker/v1/sessions/{session_id}/history")
async def history(
    session_id: str,
    request: Request,
    harness: str = Query(default=""),
    limit: int = Query(default=200, ge=0),
    offset: int = Query(default=0, ge=0),
):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness.strip() or None)
    if not meta:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(get_agent_history, session_id, limit, offset, meta.get("harness") or harness or None)
    return JSONResponse(result, status_code=200 if result.get("success") else 404)


@router.post("/worker/v1/sessions/{session_id}/send")
async def send(session_id: str, request: Request, harness: str = Query(default="")):
    body = await _json_body(request)
    meta = await asyncio.to_thread(get_agent_session, session_id, harness.strip() or None)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    if not can_write_session(meta, current_user(request)):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(
        send_agent_message,
        session_id,
        body.get("message") or body.get("text") or "",
        meta.get("harness") or harness or None,
    )
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.post("/worker/v1/sessions/{session_id}/interrupt")
async def interrupt(session_id: str, request: Request, harness: str = Query(default="")):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness.strip() or None)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    if not can_write_session(meta, current_user(request)):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(interrupt_agent_session, session_id, meta.get("harness") or harness or None)
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.delete("/worker/v1/sessions/{session_id}")
async def delete(session_id: str, request: Request, harness: str = Query(default="")):
    result = await asyncio.to_thread(kill_agent_session, session_id, current_user(request), harness.strip() or None)
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.get("/worker/v1/tmux/sessions/{name}/capture")
async def capture_tmux(name: str, request: Request, lines: int = Query(default=80, ge=1, le=300)):
    if not owns_tmux(name, current_user(request)):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(capture_tmux_session, name, lines)
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.get("/worker/v1/sessions/{session_id}/status")
async def status(session_id: str, request: Request, harness: str = Query(default="")):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness.strip() or None)
    if not meta:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(get_agent_status, session_id, meta.get("harness") or harness or None)
    return JSONResponse(result, status_code=200 if result.get("success") else 404)
