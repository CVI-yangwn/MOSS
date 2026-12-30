"""Activity monitoring routes.

Background polling, attention projection and watchdog scanning live in
:mod:`moss.services.activity_monitor`. This module keeps the HTTP routes
and startup hooks, and exposes the monitor's symbols through
:mod:`moss._facade` so legacy callers and tests remain compatible.
"""

import asyncio
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .._facade import install_facade
from ..auth import current_user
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
from ..services import activity_monitor
from ..services.activity_monitor import (
    _attention_housekeeping_loop,
    _global_activity_monitor,
    _progress_watchdog_loop,
)

router = APIRouter()


@router.on_event("startup")
async def start_global_activity_monitor():
    asyncio.create_task(_global_activity_monitor())
    asyncio.create_task(_attention_housekeeping_loop())


@router.on_event("startup")
async def start_progress_watchdog():
    from ..services import progress_watchdog
    if progress_watchdog.enabled():
        asyncio.create_task(_progress_watchdog_loop())


@router.get("/api/activity/watchdog")
async def get_progress_watchdog():
    from ..services import progress_watchdog
    return {"enabled": progress_watchdog.enabled(), "tracks": progress_watchdog.describe_tracks()}


def _owner_visible(item: dict, user) -> bool:
    owner = item.get("ownerUserId")
    return bool(user.is_admin or not owner or owner == user.user_id or owner == "user:shared")


@router.get("/api/activity/completions")
async def get_activity_completions(request: Request, since: float = 0):
    user = current_user(request)
    async with global_activity_lock:
        server_now = time.time()
        results = [
            c for c in global_activity_completions
            if c["timestamp"] > since and _owner_visible(c, user)
        ]
    return JSONResponse(results, headers={"X-Server-Time": f"{server_now:.6f}"})


@router.post("/api/activity/test")
async def test_activity_completion(request: Request):
    body = await request.json()
    event = await event_bus.publish({
        "type": body.get("type", "session.completed"),
        "sessionId": body.get("sessionId", "test-session"),
        "localSessionId": body.get("localSessionId") or body.get("sessionId", "test-session"),
        "globalSessionId": body.get("globalSessionId"),
        "harness": body.get("harness", "test"),
        "cwd": body.get("cwd", ""),
        "cwdShort": body.get("cwdShort", "test"),
        "tmuxSession": body.get("tmuxSession", ""),
        "ownerUserId": body.get("ownerUserId"),
        "ownerUsername": body.get("ownerUsername"),
    })
    async with global_activity_lock:
        global_activity_completions.append({
            "sessionId": event["sessionId"],
            "localSessionId": event.get("localSessionId") or event["sessionId"],
            "cwdShort": event.get("cwdShort", "test"),
            "timestamp": event["timestamp"],
            "eventId": event["id"],
            "type": event["type"],
            "harness": event.get("harness"),
            "globalSessionId": event.get("globalSessionId"),
            "ownerUserId": event.get("ownerUserId"),
            "ownerUsername": event.get("ownerUsername"),
        })
    return {"ok": True, "event": event}


install_facade(__name__, (activity_monitor,))
