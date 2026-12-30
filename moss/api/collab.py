"""Collaboration room APIs."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..auth import current_user
from ..collab_rooms import (
    add_room_member,
    create_room,
    create_room_share_link,
    delete_room,
    get_room,
    get_room_for_share_link,
    list_rooms,
    remove_room_member,
    resolve_mention_targets,
)
from ..ownership import can_read_session, can_write_session
from ..services.agents.history import get_agent_history
from ..services.agents.discovery import get_agent_session, get_agent_status
from ..services.agents.control import send_agent_message
from ..services.sidecar_jobs import add_message

router = APIRouter()


class RoomCreateBody(BaseModel):
    name: str = "Collab room"
    members: list[dict[str, Any]] = Field(default_factory=list)


class RoomMemberBody(BaseModel):
    key: str = ""
    sessionId: str = ""
    localSessionId: str = ""
    globalSessionId: str = ""
    harness: str = ""
    kind: str = ""
    role: str = "member"
    tmuxSession: str = ""
    inTmux: str = ""
    tmuxName: str = ""
    title: str = ""
    cwdShort: str = ""
    name: str = ""
    cwd: str = ""


class RoomShareBody(BaseModel):
    frozen: bool = False


class RoomSendBody(BaseModel):
    message: str = ""
    fromMemberKey: str = ""
    fromSessionId: str = ""
    targetMemberKeys: list[str] = Field(default_factory=list)
    requestId: str = ""


def _model_dump(body: BaseModel) -> dict[str, Any]:
    return body.model_dump() if hasattr(body, "model_dump") else body.dict()


def _member_session_id(member: dict[str, Any]) -> str:
    return str(member.get("localSessionId") or member.get("sessionId") or "").strip()


def _find_room_member(room: dict[str, Any], *, key: str = "", session_id: str = "") -> dict[str, Any] | None:
    key = str(key or "").strip()
    session_id = str(session_id or "").strip()
    for member in room.get("members") or []:
        if not isinstance(member, dict):
            continue
        if key and member.get("key") == key:
            return member
        if session_id and _member_session_id(member) == session_id:
            return member
    return None


def _room_message_envelope(
    *,
    room_id: str,
    request_id: str,
    sender: dict[str, Any],
    target: dict[str, Any],
) -> str:
    from_sid = _member_session_id(sender)
    to_sid = _member_session_id(target)
    return (
        f"[MOSS room={room_id} message={request_id} "
        f"from={from_sid} fromMember={sender.get('key') or ''} "
        f"to={to_sid} toMember={target.get('key') or ''}]"
    )


def _history_count(member: dict[str, Any]) -> int:
    sid = _member_session_id(member)
    if not sid:
        return 0
    history = get_agent_history(sid, 0, 0, member.get("harness") or None)
    if not history.get("success"):
        return 0
    return len(history.get("messages") or [])


def _room_snapshot(room: dict[str, Any], user=None, link: dict[str, Any] | None = None, limit: int = 20) -> dict[str, Any]:
    frozen = bool(link and link.get("frozen"))
    frozen_counts = link.get("frozenMessageCounts") if isinstance(link, dict) else {}
    members = []
    for member in room.get("members") or []:
        if not isinstance(member, dict):
            continue
        sid = _member_session_id(member)
        harness = member.get("harness") or None
        item = dict(member)
        item["status"] = {"success": False, "error": "Session id missing"}
        item["history"] = {"success": False, "messages": [], "error": "Session id missing"}
        if sid:
            meta = get_agent_session(sid, harness)
            if meta:
                if user is not None and not can_read_session(meta, user):
                    item["status"] = {"success": False, "error": "Forbidden"}
                    item["history"] = {"success": False, "messages": [], "error": "Forbidden"}
                    members.append(item)
                    continue
                item["session"] = meta
                item["title"] = item.get("title") or meta.get("_customName") or meta.get("cwdShort") or sid
                item["cwd"] = item.get("cwd") or meta.get("cwd") or ""
            status = get_agent_status(sid, harness)
            item["status"] = status if isinstance(status, dict) else {"success": False, "error": "Status unavailable"}
            effective_limit = limit
            if frozen:
                frozen_count = max(0, int((frozen_counts or {}).get(item.get("key"), 0)))
                effective_limit = 0
            history = get_agent_history(sid, effective_limit, 0, harness)
            if history.get("success") and frozen:
                messages = history.get("messages") or []
                history["messages"] = messages[: max(0, int((frozen_counts or {}).get(item.get("key"), 0)))]
                history["frozen"] = True
            item["history"] = history if isinstance(history, dict) else {"success": False, "messages": [], "error": "History unavailable"}
        members.append(item)
    return {
        "success": True,
        "room": room,
        "members": members,
        "shared": bool(link),
        "frozen": frozen,
        "link": {"token": link.get("token"), "createdAt": link.get("createdAt")} if link else None,
    }


@router.get("/api/collab/rooms")
async def list_collab_rooms(request: Request):
    return JSONResponse({"success": True, "rooms": list_rooms(current_user(request))})


@router.post("/api/collab/rooms")
async def create_collab_room(body: RoomCreateBody, request: Request):
    user = current_user(request)
    try:
        room = await asyncio.to_thread(create_room, user, body.name, body.members)
    except ValueError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"success": True, "room": room})


@router.get("/api/collab/rooms/{room_id}")
async def get_collab_room(room_id: str, request: Request):
    room = await asyncio.to_thread(get_room, current_user(request), room_id)
    if not room:
        return JSONResponse({"success": False, "error": "Room not found"}, status_code=404)
    return JSONResponse({"success": True, "room": room})


@router.delete("/api/collab/rooms/{room_id}")
async def delete_collab_room(room_id: str, request: Request):
    deleted = await asyncio.to_thread(delete_room, current_user(request), room_id)
    return JSONResponse({"success": True, "deleted": deleted})


@router.post("/api/collab/rooms/{room_id}/members")
async def add_collab_room_member(room_id: str, body: RoomMemberBody, request: Request):
    user = current_user(request)
    payload = _model_dump(body)
    sid = str(payload.get("localSessionId") or payload.get("sessionId") or "").strip()
    harness = str(payload.get("harness") or payload.get("kind") or "").strip().lower()
    if sid:
        meta = await asyncio.to_thread(get_agent_session, sid, harness or None)
        if meta and not can_read_session(meta, user):
            return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    try:
        room = await asyncio.to_thread(add_room_member, user, room_id, payload)
    except ValueError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    if not room:
        return JSONResponse({"success": False, "error": "Room not found"}, status_code=404)
    return JSONResponse({"success": True, "room": room})


@router.delete("/api/collab/rooms/{room_id}/members/{member_key:path}")
async def remove_collab_room_member(room_id: str, member_key: str, request: Request):
    room = await asyncio.to_thread(remove_room_member, current_user(request), room_id, member_key)
    if not room:
        return JSONResponse({"success": False, "error": "Room not found"}, status_code=404)
    return JSONResponse({"success": True, "room": room})


@router.get("/api/collab/rooms/{room_id}/snapshot")
async def collab_room_snapshot(room_id: str, request: Request, limit: int = Query(default=20, ge=1, le=100)):
    user = current_user(request)
    room = await asyncio.to_thread(get_room, user, room_id)
    if not room:
        return JSONResponse({"success": False, "error": "Room not found"}, status_code=404)
    return JSONResponse(await asyncio.to_thread(_room_snapshot, room, user, None, limit))


@router.post("/api/collab/rooms/{room_id}/send")
async def send_collab_room_message(room_id: str, body: RoomSendBody, request: Request):
    user = current_user(request)
    room = await asyncio.to_thread(get_room, user, room_id)
    if not room:
        return JSONResponse({"success": False, "error": "Room not found"}, status_code=404)
    message = str(body.message or "").strip()
    if not message:
        return JSONResponse({"success": False, "error": "Empty message"}, status_code=400)
    sender = _find_room_member(room, key=body.fromMemberKey, session_id=body.fromSessionId)
    if not sender:
        # Allow human room broadcasts / @mention dispatches without impersonating a member session.
        sender = {
            "key": f"human:{user.user_id}",
            "sessionId": f"human:{user.user_id}",
            "localSessionId": f"human:{user.user_id}",
            "harness": "human",
            "role": "owner",
            "title": user.username or "user",
        }
    sender_sid = _member_session_id(sender)
    if not sender_sid:
        return JSONResponse({"success": False, "error": "Sender session id missing"}, status_code=400)

    requested_targets = {str(k or "").strip() for k in body.targetMemberKeys if str(k or "").strip()}
    if requested_targets:
        targets = [
            m for m in (room.get("members") or [])
            if isinstance(m, dict) and m.get("key") != sender.get("key") and m.get("key") in requested_targets
        ]
    else:
        mentioned = resolve_mention_targets(room.get("members") or [], message, exclude_key=str(sender.get("key") or ""))
        targets = mentioned or [
            m for m in (room.get("members") or [])
            if isinstance(m, dict) and m.get("key") != sender.get("key")
        ]
    if not targets:
        return JSONResponse({"success": False, "error": "No target members"}, status_code=400)

    request_id = str(body.requestId or ("roommsg_" + uuid.uuid4().hex[:20]))
    results = []
    delivered = 0
    failed = 0
    for target in targets:
        target_sid = _member_session_id(target)
        harness = target.get("harness") or None
        result: dict[str, Any]
        if not target_sid:
            result = {"success": False, "error": "Target session id missing"}
        else:
            meta = await asyncio.to_thread(get_agent_session, target_sid, harness)
            if not meta:
                result = {"success": False, "error": "Session not found"}
            elif not can_write_session(meta, user):
                result = {"success": False, "error": "Forbidden"}
            else:
                role_tag = str(target.get("role") or "member")
                envelope = _room_message_envelope(room_id=room_id, request_id=request_id, sender=sender, target=target)
                role_hint = f"[你在本协作室的角色: {role_tag}]" if role_tag and role_tag != "member" else ""
                payload = f"{envelope}\n{role_hint}\n{message}" if role_hint else f"{envelope}\n{message}"
                try:
                    result = await asyncio.to_thread(send_agent_message, target_sid, payload, harness)
                except Exception as exc:
                    result = {"success": False, "error": str(exc)}
        status = "delivered" if result.get("success") else "failed"
        if result.get("success"):
            delivered += 1
        else:
            failed += 1
        record = await asyncio.to_thread(
            add_message,
            owner_id=user.user_id,
            request_id=request_id,
            sender_session_id=sender_sid,
            recipient_session_id=target_sid,
            body=message,
            reply_to=room_id,
            status=status,
        )
        results.append({
            "memberKey": target.get("key") or "",
            "sessionId": target_sid,
            "harness": target.get("harness") or "",
            "success": bool(result.get("success")),
            "error": result.get("error") or "",
            "messageId": record.get("message_id"),
        })
    success = delivered > 0 and failed == 0
    return JSONResponse({
        "success": success,
        "roomId": room_id,
        "requestId": request_id,
        "fromMemberKey": sender.get("key") or "",
        "senderSessionId": sender_sid,
        "delivered": delivered,
        "failed": failed,
        "results": results,
    }, status_code=200 if delivered > 0 else 400)


@router.post("/api/collab/rooms/{room_id}/share-links")
async def create_collab_room_link(room_id: str, body: RoomShareBody, request: Request):
    user = current_user(request)
    room = await asyncio.to_thread(get_room, user, room_id)
    if not room:
        return JSONResponse({"success": False, "error": "Room not found"}, status_code=404)
    frozen_counts = {}
    if body.frozen:
        frozen_counts = {member.get("key"): await asyncio.to_thread(_history_count, member) for member in room.get("members", [])}
    link = await asyncio.to_thread(create_room_share_link, user, room_id, frozen=body.frozen, frozen_counts=frozen_counts)
    if not link:
        return JSONResponse({"success": False, "error": "Room not found"}, status_code=404)
    return JSONResponse({"success": True, "link": link})


@router.get("/api/collab/share-links/{token}/snapshot")
async def collab_room_share_snapshot(token: str, limit: int = Query(default=20, ge=1, le=100)):
    room, link = await asyncio.to_thread(get_room_for_share_link, token)
    if not room or not link:
        return JSONResponse({"success": False, "error": "Share link not found"}, status_code=404)
    return JSONResponse(await asyncio.to_thread(_room_snapshot, room, None, link, limit))
