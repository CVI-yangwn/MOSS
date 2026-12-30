"""Skills, waiting state, directory browsing, rewind and search routes."""

import asyncio
import os
from fastapi import Query, Request
from fastapi.responses import JSONResponse

from ...auth import current_user
from ...ownership import can_read_session, can_write_session
from ...sessions.claude_discovery import get_session_metadata
from ...sessions.claude_history import rewind_session, search_history
from ...sessions.ids import _validate_session_id
from ...sessions.skills import discover_skills
from ...sessions.pane_state import check_tmux_waiting
from .common import router


def _merge_shared_skills(native_skills: list[dict], shared_skills: list[dict]) -> list[dict]:
    merged = list(native_skills or [])
    seen_cmds = {str(item.get("cmd") or "").lower() for item in merged if isinstance(item, dict)}
    for item in shared_skills or []:
        cmd_key = str(item.get("cmd") or "").lower()
        if not cmd_key or cmd_key in seen_cmds:
            continue
        seen_cmds.add(cmd_key)
        merged.append(item)
    return merged


@router.get("/api/skills")
async def list_skills(request: Request, cwd: str = "", harness: str = "", session: str = ""):
    from ...services.shared_skills import discover_shared_skills

    shared = await asyncio.to_thread(discover_shared_skills)
    if harness == "agy":
        from ...agent_bridge.agy import AgyHarness, discover_skills as agy_skills
        native = await asyncio.to_thread(AgyHarness().get_session, session)
        if not native:
            return JSONResponse([], status_code=404)
        if not can_read_session(native.public(), current_user(request)):
            return JSONResponse([], status_code=403)
        skills = await asyncio.to_thread(agy_skills, native)
        return JSONResponse(_merge_shared_skills(skills, shared))
    if harness == "hermes":
        from ...agent_bridge.hermes import HermesHarness, discover_skills as hermes_skills
        native = await asyncio.to_thread(HermesHarness().get_session, session)
        if not native:
            return JSONResponse([], status_code=404)
        if not can_read_session(native.public(), current_user(request)):
            return JSONResponse([], status_code=403)
        skills = await asyncio.to_thread(hermes_skills, native)
        return JSONResponse(_merge_shared_skills(skills, shared))
    skills = await asyncio.to_thread(discover_skills, cwd)
    return JSONResponse(_merge_shared_skills(skills, shared))


@router.get("/api/sessions/{session_id}/waiting")
async def check_waiting(session_id: str, request: Request):
    if not _validate_session_id(session_id):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)
    meta = await asyncio.to_thread(get_session_metadata, session_id)
    if meta and not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(check_tmux_waiting, session_id)
    return JSONResponse(result or {"waiting": False})


@router.get("/api/browse")
async def browse_dir(path: str = ""):
    def _browse(p: str) -> dict:
        if not p:
            p = os.path.expanduser("~")
        p = os.path.realpath(p)
        if not os.path.isdir(p):
            return {"error": "Not a directory", "path": p}
        dirs = []
        try:
            for entry in sorted(os.scandir(p), key=lambda e: e.name):
                if entry.is_dir() and not entry.name.startswith('.'):
                    dirs.append(entry.name)
        except PermissionError:
            pass
        parent = os.path.dirname(p) if p != "/" else None
        return {"path": p, "parent": parent, "dirs": dirs}
    return JSONResponse(await asyncio.to_thread(_browse, path))


@router.get("/api/complete-dir")
async def complete_dir(prefix: str = "", limit: int = Query(default=30, ge=1, le=200)):
    """Directory completions for a partially typed path (``~`` allowed).

    ``/workspace/proj`` -> dirs in ``/workspace`` starting with ``proj``;
    ``/workspace/`` -> every dir in ``/workspace``. Hidden dirs only when the typed
    name starts with ``.``. Matching is case-insensitive.
    """
    def _complete(raw: str) -> dict:
        raw = raw or ""
        expanded = os.path.expanduser(raw) if raw.startswith("~") else raw
        if not expanded.startswith("/"):
            return {"prefix": raw, "items": [], "common": ""}
        base, _, frag = expanded.rpartition("/")
        base = base or "/"
        if not os.path.isdir(base):
            return {"prefix": raw, "items": [], "common": ""}
        want = frag.lower()
        items = []
        try:
            with os.scandir(base) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(".") and not frag.startswith("."):
                        continue
                    if not name.lower().startswith(want):
                        continue
                    try:
                        if not entry.is_dir():
                            continue
                    except OSError:
                        continue
                    items.append(name)
        except (PermissionError, OSError):
            pass
        items.sort(key=lambda n: (not n.startswith(frag), n.lower()))
        common = os.path.commonprefix(items) if items else ""
        join = (lambda n: (base.rstrip("/") + "/" + n))
        return {
            "prefix": raw,
            "base": base,
            "items": [join(n) for n in items[:limit]],
            "total": len(items),
            "common": join(common) if common and len(common) > len(frag) else "",
        }
    return JSONResponse(await asyncio.to_thread(_complete, prefix))


@router.post("/api/mkdir")
async def make_directory(request: Request):
    body = await request.json()
    path = body.get("path", "").strip()
    if not path or not os.path.isabs(path):
        return JSONResponse({"error": "Absolute path required"}, status_code=400)
    if os.path.exists(path):
        return JSONResponse({"error": "Path already exists"}, status_code=400)
    try:
        os.makedirs(path, exist_ok=True)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    return JSONResponse({"success": True, "path": path})


@router.post("/api/summary")
async def summarize_text(request: Request):
    body = await request.json()
    text = body.get("text", "").strip()
    if not text:
        return JSONResponse({"error": "text required"}, status_code=400)

    def _call_summary(t):
        import requests as req
        summary_url = os.environ.get("SUMMARY_SERVER_URL", "http://127.0.0.1:8201")
        s = req.Session()
        s.trust_env = False
        resp = s.post(f"{summary_url}/v1/chat/completions", json={
            "model": "summary",
            "messages": [
                {"role": "system", "content": "你是摘要助手。用一句话概括内容，适合语音播报，不超过30字。"},
                {"role": "user", "content": f"概括：{t[:500]}"},
            ],
            "max_tokens": 100, "temperature": 0.3,
            "chat_template_kwargs": {"enable_thinking": False},
        }, timeout=15)
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"].get("content", "")

    try:
        content = await asyncio.to_thread(_call_summary, text)
        return JSONResponse({"summary": content or text[:30]})
    except Exception:
        return JSONResponse({"summary": text.split('\n')[0][:40]})


@router.post("/api/sessions/{session_id}/rewind")
async def rewind_session_endpoint(session_id: str, request: Request):
    if not _validate_session_id(session_id):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)
    body = await request.json()
    target_uuid = body.get("uuid", "").strip()
    mode = body.get("mode", "rewind")

    if not target_uuid:
        return JSONResponse({"error": "uuid is required"}, status_code=400)
    if mode not in ("rewind", "fork"):
        return JSONResponse({"error": "mode must be 'rewind' or 'fork'"}, status_code=400)

    meta = await asyncio.to_thread(get_session_metadata, session_id)
    if not meta:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_write_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    cwd = meta.get("cwd", os.path.expanduser("~"))

    result = await asyncio.to_thread(rewind_session, session_id, cwd, target_uuid, mode)
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.get("/api/search")
async def search_history_endpoint(
    request: Request,
    q: str = Query(default="", min_length=1),
    sessionId: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
):
    if len(q) < 2:
        return JSONResponse({"error": "Query too short (min 2 chars)"}, status_code=400)
    if sessionId and not _validate_session_id(sessionId):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)

    cwd = ""
    if sessionId:
        meta = await asyncio.to_thread(get_session_metadata, sessionId)
        cwd = meta.get("cwd", "") if meta else ""
        if meta and not can_read_session(meta, current_user(request)):
            return JSONResponse({"error": "Forbidden"}, status_code=403)

    results = await asyncio.to_thread(
        search_history, q, sessionId or None, cwd or None, limit
    )
    return JSONResponse({"query": q, "results": results, "total": len(results)})
