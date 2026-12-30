"""Queue management routes."""

import asyncio
import time

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..core.state import (
    queue_tracker, tmux_active, tmux_queues,
    tmux_queue_get_status, tmux_queue_remove, tmux_queue_clear,
)

router = APIRouter()


@router.get("/api/queue")
async def get_queue_status():
    result = []
    all_sids = set(list(queue_tracker.keys()) + list(tmux_active.keys()) + list(tmux_queues.keys()))
    for sid in all_sids:
        tmux_status = tmux_queue_get_status(sid)
        tracker = queue_tracker.get(sid, {})
        active_msg = None
        elapsed_val = None
        queued_list = []

        if tmux_status["active"]:
            active_msg = tmux_status["active"]["message"]
            elapsed_val = tmux_status["active"]["elapsed"]
            queued_list = [{"message": e["message"], "id": e["id"]} for e in tmux_status["queued"]]
        elif tracker.get("active"):
            active_msg = tracker["active"]
            elapsed_val = round(time.time() - tracker["startedAt"]) if tracker.get("startedAt") else None
            queued_list = [{"message": m, "id": None} for m in tracker.get("queued", [])]
        else:
            queued_list = [{"message": e["message"], "id": e["id"]} for e in tmux_status["queued"]]

        if not active_msg and not queued_list:
            continue

        result.append({
            "sessionId": sid,
            "cwdShort": tracker.get("cwdShort", ""),
            "active": active_msg,
            "elapsed": elapsed_val,
            "queued": queued_list,
        })
    return JSONResponse(result)


@router.delete("/api/queue/{session_id}/{msg_id}")
async def remove_queue_item(session_id: str, msg_id: int):
    removed = tmux_queue_remove(session_id, msg_id)
    if removed:
        return JSONResponse({"success": True})
    return JSONResponse({"success": False, "error": "Message not found or already active"}, status_code=404)


@router.delete("/api/queue/{session_id}")
async def clear_session_queue(session_id: str):
    count = tmux_queue_clear(session_id)
    return JSONResponse({"success": True, "removed": count})
