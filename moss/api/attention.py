"""Owner-scoped Attention ledger and projection API."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..auth import current_user
from ..services.agents.control import kill_agent_session
from ..services.attention_events import append_event, get_event, list_attention, rebuild_projection, set_item_state


router = APIRouter()


class AttentionEventBody(BaseModel):
    source: str = Field(min_length=1, max_length=120)
    sourceEventId: str = Field(min_length=1, max_length=240)
    sourceSeq: int | None = Field(default=None, ge=0)
    eventType: str = Field(min_length=1, max_length=120)
    reason: str
    evidenceLevel: str
    globalSessionId: str = ""
    sessionId: str = ""
    runId: str = ""
    title: str = Field(default="", max_length=500)
    summary: str = Field(default="", max_length=20_000)
    occurredAt: str = ""
    payload: dict = Field(default_factory=dict)
    adapterVersion: str = Field(default="", max_length=80)
    causationId: str = Field(default="", max_length=240)
    correlationId: str = Field(default="", max_length=240)
    observedAt: str = ""


class AttentionStateBody(BaseModel):
    read: bool | None = None
    resolved: bool | None = None
    snoozedUntil: str | None = None


class AttentionActionBody(BaseModel):
    action: str


@router.post("/api/attention/events")
async def post_attention_event(body: AttentionEventBody, request: Request):
    user = current_user(request)
    try:
        event, created = await asyncio.to_thread(
            append_event, owner_id=user.user_id, source=body.source,
            source_event_id=body.sourceEventId, source_seq=body.sourceSeq,
            event_type=body.eventType, reason=body.reason, evidence_level=body.evidenceLevel,
            global_session_id=body.globalSessionId, session_id=body.sessionId, run_id=body.runId,
            title=body.title, summary=body.summary, occurred_at=body.occurredAt, payload=body.payload,
            adapter_version=body.adapterVersion, causation_id=body.causationId,
            correlation_id=body.correlationId, observed_at=body.observedAt,
        )
    except ValueError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"success": True, "created": created, "event": event}, status_code=201 if created else 200)


@router.get("/api/attention")
async def get_attention(
    request: Request, includeRead: bool = False, includeResolved: bool = False,
    includeSnoozed: bool = False, sessionId: str = "",
    limit: int = Query(100, ge=1, le=500),
):
    result = await asyncio.to_thread(
        list_attention, current_user(request).user_id, include_read=includeRead,
        include_resolved=includeResolved, include_snoozed=includeSnoozed,
        session_id=sessionId, limit=limit,
    )
    return JSONResponse({"success": True, **result})


@router.patch("/api/attention/{event_id}")
async def patch_attention(event_id: str, body: AttentionStateBody, request: Request):
    if body.read is None and body.resolved is None and body.snoozedUntil is None:
        return JSONResponse({"success": False, "error": "No state change requested"}, status_code=400)
    state = await asyncio.to_thread(
        set_item_state, current_user(request).user_id, event_id,
        read=body.read, resolved=body.resolved, snoozed_until=body.snoozedUntil,
    )
    if not state:
        return JSONResponse({"success": False, "error": "Attention item not found"}, status_code=404)
    return JSONResponse({"success": True, "state": state})


@router.post("/api/attention/{event_id}/action")
async def post_attention_action(event_id: str, body: AttentionActionBody, request: Request):
    user = current_user(request)
    event = await asyncio.to_thread(get_event, user.user_id, event_id)
    if not event:
        return JSONResponse({"success": False, "error": "Attention item not found"}, status_code=404)
    payload = event.get("payload") or {}
    if body.action != "kill" or payload.get("action") != "kill_idle_session":
        return JSONResponse({"success": False, "error": "Unsupported attention action"}, status_code=400)
    session_id = str(event.get("session_id") or "")
    result = await asyncio.to_thread(kill_agent_session, session_id, user, payload.get("harness") or None)
    if not result.get("success"):
        return JSONResponse(result, status_code=400)
    state = await asyncio.to_thread(set_item_state, user.user_id, event_id, read=True, resolved=True)
    return JSONResponse({"success": True, "result": result, "state": state})


@router.post("/api/attention/rebuild")
async def post_attention_rebuild(request: Request):
    result = await asyncio.to_thread(rebuild_projection, current_user(request).user_id)
    return JSONResponse({"success": True, **result})
