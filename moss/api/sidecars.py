"""Owner-scoped inter-session message endpoints."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..auth import current_user
from ..ownership import can_write_session
from ..services.agents.control import send_agent_message
from ..services.agents.discovery import get_agent_session
from ..services.sidecar_jobs import add_message, list_messages, mark_message_read

router = APIRouter()


class MessageReplyBody(BaseModel):
    requestId: str
    recipientSessionId: str
    message: str
    senderSessionId: str = ""
    harness: str = ""


@router.get("/api/messages")
async def get_messages(request: Request, replyTo: str = "", unreadOnly: bool = False, limit: int = Query(50, ge=1, le=200)):
    user = current_user(request)
    items = await asyncio.to_thread(list_messages, user.user_id, reply_to=replyTo, unread_only=unreadOnly, limit=limit)
    return JSONResponse({"success": True, "messages": items})


@router.post("/api/messages/reply")
async def reply_message(body: MessageReplyBody, request: Request):
    user = current_user(request)
    if not body.requestId or not body.message.strip() or not body.recipientSessionId:
        return JSONResponse({"success": False, "error": "requestId, recipientSessionId and message are required"}, status_code=400)
    meta = await asyncio.to_thread(get_agent_session, body.recipientSessionId, body.harness or None)
    if not meta or not can_write_session(meta, user):
        return JSONResponse({"success": False, "error": "Recipient session not found"}, status_code=404)
    sender = body.senderSessionId or ""
    envelope = f"[MOSS message id=msg_{body.requestId} replyTo={body.requestId} from={sender or user.username}]\n{body.message.strip()}"
    result = await asyncio.to_thread(send_agent_message, body.recipientSessionId, envelope, body.harness or None)
    record = await asyncio.to_thread(
        add_message,
        owner_id=user.user_id,
        request_id="msg_" + body.requestId,
        sender_session_id=sender,
        recipient_session_id=body.recipientSessionId,
        body=body.message.strip(),
        reply_to=body.requestId,
        status="delivered" if result.get("success") else "failed",
    )
    return JSONResponse({"success": bool(result.get("success")), "message": record, **result}, status_code=200 if result.get("success") else 400)


@router.post("/api/messages/{message_id}/ack")
async def ack_message(message_id: str, request: Request):
    item = await asyncio.to_thread(mark_message_read, message_id, current_user(request).user_id)
    if not item:
        return JSONResponse({"success": False, "error": "Message not found"}, status_code=404)
    return JSONResponse({"success": True, "message": item})
