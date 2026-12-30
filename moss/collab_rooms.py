"""Owner-scoped collaboration rooms for grouping agent sessions."""

from __future__ import annotations

import re
import secrets
import time
from typing import Any

from .auth import CurrentUser
from .ownership import _load, _save

ROOM_PERMISSIONS = {"read", "write"}
ROOM_ROLES = {"builder", "reviewer", "architect", "tester", "member"}
MAX_ROOMS_PER_USER = 24
MAX_MEMBERS_PER_ROOM = 16


def _clean_role(value: Any) -> str:
    role = str(value or "member").strip().lower()
    return role if role in ROOM_ROLES else "member"


def resolve_mention_targets(members: list[dict[str, Any]], message: str, *, exclude_key: str = "") -> list[dict[str, Any]]:
    """Resolve @harness / @role / @title / @all mentions in a room message."""
    tokens = [m.lower() for m in re.findall(r"@([A-Za-z0-9_.:-]+)", str(message or ""))]
    if not tokens:
        return []
    eligible = [m for m in members if isinstance(m, dict) and m.get("key") != exclude_key]
    if "all" in tokens:
        return eligible
    aliases = {"cc": "claude", "antigravity": "agy"}
    normalized = {aliases.get(t, t) for t in tokens}
    matched: list[dict[str, Any]] = []
    seen: set[str] = set()
    for member in eligible:
        key = str(member.get("key") or "")
        if key in seen:
            continue
        harness = str(member.get("harness") or "").lower()
        role = _clean_role(member.get("role"))
        title = str(member.get("title") or "").lower()
        if harness in normalized or role in normalized or any(t and t == title for t in normalized):
            matched.append(member)
            seen.add(key)
    return matched


def _now() -> int:
    return int(time.time())


def _room_id() -> str:
    return "room_" + secrets.token_urlsafe(12).replace("-", "").replace("_", "")[:16]


def _clean_title(value: str, fallback: str = "Collab room") -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:80] or fallback


def _room_owner(user: CurrentUser) -> dict[str, str]:
    return {"userId": user.user_id, "username": user.username}


def _public_room(room: dict[str, Any]) -> dict[str, Any]:
    return {
        "roomId": room.get("roomId", ""),
        "name": room.get("name", ""),
        "ownerUserId": room.get("ownerUserId", ""),
        "ownerUsername": room.get("ownerUsername", ""),
        "createdAt": room.get("createdAt"),
        "updatedAt": room.get("updatedAt"),
        "members": [dict(m) for m in room.get("members", []) if isinstance(m, dict)],
    }


def _clean_member(member: dict[str, Any]) -> dict[str, Any]:
    harness = str(member.get("harness") or member.get("kind") or "").strip().lower()
    session_id = str(member.get("sessionId") or member.get("localSessionId") or "").strip()
    local_session_id = str(member.get("localSessionId") or session_id).strip()
    global_session_id = str(member.get("globalSessionId") or "").strip()
    tmux_session = str(member.get("tmuxSession") or member.get("inTmux") or member.get("tmuxName") or "").strip()
    if not session_id and tmux_session:
        session_id = f"tmux:{tmux_session}"
    if not local_session_id:
        local_session_id = session_id
    key = str(member.get("key") or global_session_id or f"local:{harness}:{local_session_id or tmux_session}").strip()
    if not key:
        raise ValueError("member key is required")
    if not harness:
        raise ValueError("member harness is required")
    if not session_id and not tmux_session:
        raise ValueError("member sessionId or tmuxSession is required")
    return {
        "key": key,
        "sessionId": session_id,
        "localSessionId": local_session_id,
        "globalSessionId": global_session_id,
        "harness": harness,
        "role": _clean_role(member.get("role")),
        "tmuxSession": tmux_session,
        "title": _clean_title(
            member.get("title") or member.get("cwdShort") or member.get("name") or tmux_session or session_id,
            "session",
        ),
        "cwd": str(member.get("cwd") or ""),
        "addedAt": int(member.get("addedAt") or _now()),
    }


def list_rooms(user: CurrentUser) -> list[dict[str, Any]]:
    rooms = _load().get("collab_rooms", {}).get(user.user_id, {})
    if not isinstance(rooms, dict):
        return []
    return sorted(
        [_public_room(room) for room in rooms.values() if isinstance(room, dict)],
        key=lambda r: int(r.get("updatedAt") or 0),
        reverse=True,
    )


def get_room(user: CurrentUser, room_id: str) -> dict[str, Any] | None:
    room = _load().get("collab_rooms", {}).get(user.user_id, {}).get(room_id)
    return _public_room(room) if isinstance(room, dict) else None


def create_room(user: CurrentUser, name: str, members: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    data = _load()
    rooms = data["collab_rooms"].setdefault(user.user_id, {})
    room_id = _room_id()
    now = _now()
    clean_members = []
    for member in members or []:
        clean_members.append(_clean_member(member))
    room = {
        "roomId": room_id,
        "name": _clean_title(name, "Collab room"),
        "ownerUserId": user.user_id,
        "ownerUsername": user.username,
        "createdAt": now,
        "updatedAt": now,
        "members": clean_members[:MAX_MEMBERS_PER_ROOM],
    }
    rooms[room_id] = room
    if len(rooms) > MAX_ROOMS_PER_USER:
        oldest = sorted(rooms.values(), key=lambda r: int(r.get("updatedAt") or 0))[0]
        rooms.pop(oldest.get("roomId"), None)
    _save(data)
    return _public_room(room)


def delete_room(user: CurrentUser, room_id: str) -> bool:
    data = _load()
    rooms = data["collab_rooms"].setdefault(user.user_id, {})
    existed = rooms.pop(room_id, None) is not None
    if existed:
        _save(data)
    return existed


def add_room_member(user: CurrentUser, room_id: str, member: dict[str, Any]) -> dict[str, Any] | None:
    data = _load()
    room = data["collab_rooms"].setdefault(user.user_id, {}).get(room_id)
    if not isinstance(room, dict):
        return None
    clean = _clean_member(member)
    members = [m for m in room.get("members", []) if isinstance(m, dict) and m.get("key") != clean["key"]]
    members.insert(0, clean)
    room["members"] = members[:MAX_MEMBERS_PER_ROOM]
    room["updatedAt"] = _now()
    _save(data)
    return get_room(user, room_id)


def remove_room_member(user: CurrentUser, room_id: str, member_key: str) -> dict[str, Any] | None:
    data = _load()
    room = data["collab_rooms"].setdefault(user.user_id, {}).get(room_id)
    if not isinstance(room, dict):
        return None
    room["members"] = [m for m in room.get("members", []) if isinstance(m, dict) and m.get("key") != member_key]
    room["updatedAt"] = _now()
    _save(data)
    return get_room(user, room_id)


def create_room_share_link(
    user: CurrentUser,
    room_id: str,
    *,
    frozen: bool = False,
    frozen_counts: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    room = get_room(user, room_id)
    if not room:
        return None
    token = secrets.token_urlsafe(18)
    now = _now()
    link = {
        "token": token,
        "roomOwnerUserId": user.user_id,
        "roomId": room_id,
        "createdBy": _room_owner(user),
        "createdAt": now,
        "frozen": bool(frozen),
        "frozenAt": now if frozen else None,
        "frozenMessageCounts": frozen_counts or {},
    }
    data = _load()
    data["collab_room_share_links"][token] = link
    _save(data)
    return dict(link)


def get_room_share_link(token: str) -> dict[str, Any] | None:
    link = _load().get("collab_room_share_links", {}).get(token)
    return dict(link) if isinstance(link, dict) else None


def get_room_for_share_link(token: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    link = get_room_share_link(token)
    if not link:
        return None, None
    owner_id = link.get("roomOwnerUserId") or ""
    room_id = link.get("roomId") or ""
    room = _load().get("collab_rooms", {}).get(owner_id, {}).get(room_id)
    return (_public_room(room) if isinstance(room, dict) else None), link
