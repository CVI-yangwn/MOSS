"""Hook gateway API — pre/post tool-use enforcement."""

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..services.hook_engine import (
    evaluate_pre, record_post, get_rules, add_rule,
    update_rule, mark_false_positive, get_stats,
)

router = APIRouter()


def _is_loopback(request: Request) -> bool:
    import ipaddress
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@router.post("/api/hooks/lifecycle")
async def hook_lifecycle(request: Request):
    """Agent lifecycle hooks (Stop, UserPromptSubmit ...) from locally running CLIs."""
    # Hooks run as children of the agent on this host; nothing remote has a reason to call this.
    if not _is_loopback(request):
        return JSONResponse({"error": "loopback only"}, status_code=403)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    from ..services.lifecycle_events import handle_lifecycle_hook
    return JSONResponse(await handle_lifecycle_hook(body))


@router.post("/api/hooks/pre")
async def hook_pre(request: Request):
    body = await request.json()
    tool_name = body.get("tool_name", "")
    tool_input = body.get("tool_input", {})
    session_id = body.get("session_id", "")
    result = await asyncio.to_thread(evaluate_pre, tool_name, tool_input, session_id)
    return JSONResponse(result)


@router.post("/api/hooks/post")
async def hook_post(request: Request):
    body = await request.json()
    result = await asyncio.to_thread(
        record_post,
        body.get("tool_name", ""),
        body.get("tool_input", {}),
        body.get("tool_result", {}),
        body.get("session_id", ""),
    )
    return JSONResponse(result)


@router.get("/api/hooks/rules")
async def list_rules():
    rules = await asyncio.to_thread(get_rules)
    return JSONResponse(rules)


@router.post("/api/hooks/rules")
async def create_rule(request: Request):
    body = await request.json()
    if not body.get("pattern"):
        return JSONResponse({"error": "pattern is required"}, status_code=400)
    rule = await asyncio.to_thread(add_rule, body)
    return JSONResponse(rule, status_code=201)


@router.put("/api/hooks/rules/{rule_id}")
async def update_rule_endpoint(rule_id: str, request: Request):
    body = await request.json()
    result = await asyncio.to_thread(update_rule, rule_id, body)
    if not result:
        return JSONResponse({"error": "Rule not found"}, status_code=404)
    return JSONResponse(result)


@router.post("/api/hooks/rules/{rule_id}/false-positive")
async def false_positive(rule_id: str):
    result = await asyncio.to_thread(mark_false_positive, rule_id)
    if not result:
        return JSONResponse({"error": "Rule not found"}, status_code=404)
    return JSONResponse(result)


@router.get("/api/hooks/stats")
async def hooks_stats():
    stats = await asyncio.to_thread(get_stats)
    return JSONResponse(stats)
