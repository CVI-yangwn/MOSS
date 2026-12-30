"""Logical-user auth endpoints."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from pydantic import BaseModel

from ..agent_secrets import get_owner_config_mode
from ..auth import clear_auth_cookie, current_user, default_username, set_auth_cookie, user_from_login
from ..ownership import (
    archive_session,
    archive_session_group,
    create_session_group,
    delete_session_group,
    get_user_preferences,
    list_session_archives,
    list_session_groups,
    list_fork_families,
    list_session_pins,
    pin_session,
    set_session_group_member,
    set_user_preferences,
    restore_session_group,
    unarchive_session,
    unpin_session,
    update_session_group,
)

router = APIRouter()


class LoginBody(BaseModel):
    username: str = ""
    sk: str = ""


class UserPreferencesBody(BaseModel):
    show_shared_sessions: bool = True


class SessionPinBody(BaseModel):
    key: str = ""
    sessionId: str = ""
    localSessionId: str = ""
    globalSessionId: str = ""
    harness: str = ""
    kind: str = ""
    tmuxSession: str = ""
    inTmux: str = ""
    tmuxName: str = ""
    title: str = ""
    cwdShort: str = ""
    name: str = ""
    cwd: str = ""


class SessionGroupCreateBody(BaseModel):
    name: str = ""
    color: str = ""


class SessionGroupPatchBody(BaseModel):
    """All fields optional: only the keys actually sent are applied."""

    name: str | None = None
    color: str | None = None
    collapsed: bool | None = None
    order: int | None = None
    members: list[str] | None = None


class SessionGroupMemberBody(BaseModel):
    key: str = ""


def _user_with_config_mode(user) -> dict:
    info = get_owner_config_mode(user.user_id)
    return {
        **user.public(),
        "default_username": default_username(),
        "config_mode": info["mode"],
        "config_mode_chosen": info["chosen"],
        "needs_config_choice": info["needs_choice"],
    }


@router.get("/api/auth/me")
async def me(request: Request):
    return JSONResponse(_user_with_config_mode(current_user(request)))


@router.get("/api/auth/preferences")
async def preferences(request: Request):
    return JSONResponse(get_user_preferences(current_user(request)))


@router.post("/api/auth/preferences")
async def update_preferences(body: UserPreferencesBody, request: Request):
    preferences = set_user_preferences(
        current_user(request),
        show_shared_sessions=body.show_shared_sessions,
    )
    return JSONResponse({"ok": True, **preferences})


@router.get("/api/auth/session-pins")
async def session_pins(request: Request):
    return JSONResponse({"ok": True, "pins": list_session_pins(current_user(request))})


@router.post("/api/auth/session-pins")
async def add_session_pin(body: SessionPinBody, request: Request):
    try:
        payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
        pins = pin_session(current_user(request), payload)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "pins": pins})


@router.delete("/api/auth/session-pins/{pin_key:path}")
async def delete_session_pin(pin_key: str, request: Request):
    return JSONResponse({"ok": True, "pins": unpin_session(current_user(request), pin_key)})


class SessionSeenBody(BaseModel):
    marks: dict[str, str]


@router.post("/api/auth/session-seen")
async def post_session_seen(body: SessionSeenBody, request: Request):
    """Mark sessions as looked at, up to the given lastActivity (never backwards)."""
    from ..ownership import mark_sessions_seen
    if len(body.marks) > 50:
        return JSONResponse({"ok": False, "error": "too many marks"}, status_code=400)
    return JSONResponse({"ok": True, "seen": mark_sessions_seen(current_user(request), body.marks)})


@router.get("/api/auth/session-archives")
async def session_archives(request: Request):
    return JSONResponse({"ok": True, "archives": list_session_archives(current_user(request))})


@router.post("/api/auth/session-archives")
async def add_session_archive(body: SessionPinBody, request: Request):
    try:
        payload = body.model_dump() if hasattr(body, "model_dump") else body.dict()
        archives = archive_session(current_user(request), payload)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "archives": archives})


@router.delete("/api/auth/session-archives/{archive_key:path}")
async def delete_session_archive(archive_key: str, request: Request):
    return JSONResponse({"ok": True, "archives": unarchive_session(current_user(request), archive_key)})


# ── Manual session groups ──
# A view-only overlay on the sidebar: groups hold session keys (the same keys
# pins use), never sessions themselves, so deleting a group cannot lose work.


@router.get("/api/auth/session-groups")
async def session_groups(request: Request):
    user = current_user(request)
    return JSONResponse({
        "ok": True,
        "groups": list_session_groups(user),
        "forkFamilies": list_fork_families(user),
    })


@router.post("/api/auth/session-groups")
async def add_session_group(body: SessionGroupCreateBody, request: Request):
    user = current_user(request)
    try:
        group = create_session_group(user, body.name, body.color)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "group": group, "groups": list_session_groups(user)})


@router.patch("/api/auth/session-groups/{group_id}")
async def patch_session_group(group_id: str, body: SessionGroupPatchBody, request: Request):
    user = current_user(request)
    dumped = body.model_dump(exclude_unset=True) if hasattr(body, "model_dump") else body.dict()
    patch = {k: v for k, v in dumped.items() if v is not None}
    try:
        group = update_session_group(user, group_id, patch)
    except KeyError:
        return JSONResponse({"ok": False, "error": "group not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "group": group, "groups": list_session_groups(user)})


@router.post("/api/auth/session-groups/{group_id}/archive")
async def archive_group(group_id: str, request: Request):
    try:
        result = archive_session_group(current_user(request), group_id)
    except KeyError:
        return JSONResponse({"ok": False, "error": "group not found"}, status_code=404)
    return JSONResponse({"ok": True, **result})


@router.post("/api/auth/session-groups/{group_id}/restore")
async def restore_group(group_id: str, request: Request):
    try:
        result = restore_session_group(current_user(request), group_id)
    except KeyError:
        return JSONResponse({"ok": False, "error": "group not found"}, status_code=404)
    return JSONResponse({"ok": True, **result})


@router.delete("/api/auth/session-groups/{group_id}")
async def remove_session_group(group_id: str, request: Request):
    user = current_user(request)
    return JSONResponse({"ok": True, "groups": delete_session_group(user, group_id)})


@router.post("/api/auth/session-groups/{group_id}/members")
async def add_session_group_member(group_id: str, body: SessionGroupMemberBody, request: Request):
    user = current_user(request)
    try:
        groups = set_session_group_member(user, group_id, body.key, member=True)
    except KeyError:
        return JSONResponse({"ok": False, "error": "group not found"}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "groups": groups})


@router.delete("/api/auth/session-groups/{group_id}/members/{key:path}")
async def delete_session_group_member(group_id: str, key: str, request: Request):
    """Remove a session from a group. ``group_id`` of ``-`` drops it from all."""
    user = current_user(request)
    try:
        groups = set_session_group_member(
            user,
            "" if group_id == "-" else group_id,
            key,
            member=False,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "groups": groups})


@router.post("/api/auth/login")
async def login(body: LoginBody, request: Request):
    try:
        user = user_from_login(body.username, body.sk)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    # Bind the SK to this user's own harness configs (claude/codex/pi via the
    # ebill gateway) at login — bootstrap no longer collects keys, so a named user
    # brings theirs here and it stays isolated per owner. No-op without an SK.
    bound: list[str] = []
    if body.username.strip() and body.sk.strip():
        try:
            from ..agent_secrets import bind_owner_sk
            bound = bind_owner_sk(user.user_id, body.sk)
        except Exception:
            bound = []
    resp = JSONResponse({"ok": True, "user": _user_with_config_mode(user), "boundHarnesses": bound})
    set_auth_cookie(resp, user, request)
    return resp


@router.post("/api/auth/logout")
async def logout():
    resp = JSONResponse({"ok": True})
    clear_auth_cookie(resp)
    return resp
