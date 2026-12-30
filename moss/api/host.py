"""Host-control API: owner-scoped tmux operations and bounded command exec.

Backs the ``moss_tmux_new`` / ``moss_tmux_send`` / ``moss_tmux_capture`` /
``moss_exec`` MCP tools. All routes authenticate via :func:`current_user` and
delegate to :mod:`moss.services.host_ops`, which enforces tmux ownership,
strips secret-bearing env vars, and redacts/truncates output.
"""

import asyncio

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from ..auth import current_user
from ..services.host_ops import (
    host_exec,
    host_tmux_capture,
    host_tmux_new,
    host_tmux_send,
)

router = APIRouter()


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _status(result: dict) -> int:
    if result.get("success"):
        return 200
    if result.get("error") == "Forbidden":
        return 403
    if str(result.get("error", "")).startswith("no such tmux session"):
        return 404
    return 400


@router.post("/api/host/tmux")
async def tmux_new(request: Request):
    body = await _json_body(request)
    result = await asyncio.to_thread(
        host_tmux_new,
        current_user(request),
        str(body.get("name") or "").strip(),
        str(body.get("workDir") or body.get("work_dir") or "").strip(),
        str(body.get("command") or "").strip(),
    )
    return JSONResponse(result, status_code=_status(result))


@router.post("/api/host/tmux/{name}/send")
async def tmux_send(name: str, request: Request):
    body = await _json_body(request)
    keys = body.get("keys")
    if keys is None:
        keys = body.get("command") or body.get("text") or ""
    enter = body.get("enter", True)
    result = await asyncio.to_thread(
        host_tmux_send, current_user(request), name, str(keys), bool(enter)
    )
    return JSONResponse(result, status_code=_status(result))


@router.get("/api/host/tmux/{name}/capture")
async def tmux_capture(name: str, request: Request, lines: int = Query(default=200)):
    result = await asyncio.to_thread(
        host_tmux_capture, current_user(request), name, lines
    )
    return JSONResponse(result, status_code=_status(result))


@router.post("/api/host/exec")
async def exec_command(request: Request):
    body = await _json_body(request)
    result = await asyncio.to_thread(
        host_exec,
        current_user(request),
        str(body.get("command") or ""),
        str(body.get("workDir") or body.get("work_dir") or "").strip(),
        body.get("timeout", 30),
    )
    return JSONResponse(result, status_code=_status(result))
