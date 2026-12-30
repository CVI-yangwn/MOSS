"""API endpoints for per-user personal sticky notes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..auth import current_user
from ..services.notes import get_user_notes, update_user_note

router = APIRouter(tags=["notes"])


class NoteUpdateBody(BaseModel):
    scope: str = "global"
    sessionKey: str = ""
    content: str = ""
    links: list[dict[str, Any]] = Field(default_factory=list)
    label: str = ""


@router.get("/api/notes")
async def get_notes(request: Request):
    doc = get_user_notes(current_user(request))
    return JSONResponse({"ok": True, **doc})


@router.put("/api/notes")
async def put_notes(body: NoteUpdateBody, request: Request):
    try:
        doc = update_user_note(
            current_user(request),
            scope=body.scope,
            content=body.content,
            links=body.links,
            session_key=body.sessionKey,
            label=body.label,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, **doc})
