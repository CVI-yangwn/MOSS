"""Unified agent session API for Claude and Codex."""

import asyncio
import concurrent.futures
import hashlib
import os
import threading
import time
import uuid

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response

from ..auth import current_user
from ..ownership import can_read_session, can_write_session, session_group_context, set_session_name
from ..services.agents.shares import (
    create_agent_session_share_link,
    get_agent_history_by_share_link,
    get_agent_session_by_share_link,
    list_agent_session_shares,
    share_agent_session,
    unshare_agent_session,
    update_agent_session_share,
)
from ..services.agents.control import (
    create_agent_session,
    interrupt_agent_session,
    kill_agent_session,
    send_agent_message,
)
from ..services.agents.history import (
    export_agent_history,
    export_agent_suixinda,
    list_agent_turns,
    get_agent_history,
    get_agent_history_from_meta,
)
from ..services.agents.forks import fork_agent_session, migrate_agent_session
from ..services.agents.discovery import (
    get_agent_session,
    get_cached_agent_session,
    get_agent_status,
    list_agent_sessions,
)
from ..services.sidecar_jobs import add_message
from ..services.session_lifecycle_audit import audit_lifecycle

router = APIRouter()

_UI_HISTORY_TEXT_LIMIT = int(os.environ.get("MOSS_UI_HISTORY_TEXT_LIMIT", "50000"))
_UI_HISTORY_IMAGE_LIMIT = int(os.environ.get("MOSS_UI_HISTORY_IMAGE_LIMIT", "120000"))
_UI_HISTORY_TOTAL_LIMIT = int(os.environ.get("MOSS_UI_HISTORY_TOTAL_LIMIT", "700000"))
_FORK_DEDUPE_TTL_SECONDS = float(os.environ.get("MOSS_FORK_DEDUPE_TTL_SECONDS", "300"))
_FORK_DEDUPE_MAX = int(os.environ.get("MOSS_FORK_DEDUPE_MAX", "256"))
_FORK_DEDUPE_LOCK = threading.Lock()
_FORK_DEDUPE: dict[str, tuple[float, dict]] = {}
# Active work is never evicted: rejecting excess distinct keys preserves dedupe.
_FORK_INFLIGHT: dict[tuple[asyncio.AbstractEventLoop, str], asyncio.Task] = {}
# History parsing is file-bound and can be expensive for multi-MB transcripts.
# Isolate it from discovery/status workers so host pressure cannot starve chat.
_HISTORY_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="moss-history")
# Background-task reads get their own workers so a slow one can never starve chat history.
_BACKGROUND_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="moss-bgtasks")


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def get_store_status() -> dict:
    from ..services.session_history_store import get_store_status as _get_store_status

    return _get_store_status()


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _request_base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _fork_dedupe_key(user_id: str, session_id: str, harness: str, fork_harness: str, request_id: str, fork_mode: str = "") -> str:
    raw = "\0".join(["fork", user_id or "", session_id or "", (harness or "").lower(), (fork_harness or "").lower(), (fork_mode or "").lower(), request_id or ""])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _fork_dedupe_lookup(key: str) -> dict | None:
    now = time.monotonic()
    with _FORK_DEDUPE_LOCK:
        expired = [item_key for item_key, (ts, _) in _FORK_DEDUPE.items() if now - ts > _FORK_DEDUPE_TTL_SECONDS]
        for item_key in expired:
            _FORK_DEDUPE.pop(item_key, None)
        item = _FORK_DEDUPE.get(key)
        return {**item[1], "deduped": True} if item else None


def _fork_dedupe_store(key: str, result: dict) -> None:
    now = time.monotonic()
    with _FORK_DEDUPE_LOCK:
        if len(_FORK_DEDUPE) >= _FORK_DEDUPE_MAX:
            oldest = min(_FORK_DEDUPE, key=lambda item_key: _FORK_DEDUPE[item_key][0])
            _FORK_DEDUPE.pop(oldest, None)
        _FORK_DEDUPE[key] = (now, dict(result))


async def _fork_singleflight(key: str, operation) -> dict:
    """Share active work, including when an HTTP waiter disconnects.

    Tasks are loop-scoped; registration has no await and is guarded for other
    event-loop threads. Only successful results enter the completed cache.
    """
    if not key:
        return await operation()
    loop = asyncio.get_running_loop()
    slot = (loop, key)
    with _FORK_DEDUPE_LOCK:
        task = _FORK_INFLIGHT.get(slot)
        joined = task is not None
        if task is None:
            if len(_FORK_INFLIGHT) >= max(1, _FORK_DEDUPE_MAX):
                return {"success": False, "error": "Too many fork requests in flight; retry later"}
            async def run():
                cached = _fork_dedupe_lookup(key)
                if cached is not None:
                    return cached
                result = await operation()
                if result.get("success"):
                    _fork_dedupe_store(key, result)
                return result
            task = loop.create_task(run())
            _FORK_INFLIGHT[slot] = task
            def finished(done):
                with _FORK_DEDUPE_LOCK:
                    if _FORK_INFLIGHT.get(slot) is done:
                        _FORK_INFLIGHT.pop(slot, None)
                # Retrieve failures even if all HTTP waiters were cancelled.
                if not done.cancelled():
                    done.exception()
            task.add_done_callback(finished)
    result = await asyncio.shield(task)
    return {**result, "deduped": True} if joined else dict(result)


def _truncate_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    omitted = len(value) - limit
    return value[:limit].rstrip() + f"\n\n[MOSS: truncated {omitted} characters for UI responsiveness; use Export for full history.]"


_SPILL_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}


def _spill_inline_image(data_url: str) -> str:
    """Write a large ``data:`` image to the upload dir and return its URL.

    Inline base64 screenshots are too big to ship in every history page, but
    dropping them hid every screenshot the agent took. The file name is the
    content hash, so repeated pages reuse one file. "" when it can't spill.
    """
    import base64
    import binascii
    from . import files as _files

    head, sep, payload = data_url.partition(",")
    if not sep or not head.startswith("data:") or ";base64" not in head:
        return ""
    ext = _SPILL_EXT.get(head[5:].split(";", 1)[0].lower())
    if not ext:
        return ""
    name = f"hist_{hashlib.sha256(payload.encode()).hexdigest()[:24]}{ext}"
    path = os.path.join(_files._UPLOAD_DIR, name)
    try:
        if os.path.isfile(path):
            os.utime(path)  # rolling retention: last use, not creation
        else:
            raw = base64.b64decode(payload, validate=False)
            os.makedirs(_files._UPLOAD_DIR, exist_ok=True)
            tmp = f"{path}.{uuid.uuid4().hex}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(raw)
            os.replace(tmp, path)
    except (OSError, ValueError, binascii.Error):
        return ""
    return f"/api/uploads/{name}"


_SPILL_MAX_AGE = float(os.environ.get("MOSS_HIST_IMAGE_MAX_AGE_DAYS", "7")) * 86400


def prune_spilled_images(now: float | None = None) -> int:
    """Delete spilled history images unused for _SPILL_MAX_AGE (rolling).

    Only ``hist_*`` files: they are a cache, rebuilt from the transcript the
    next time that history page is opened. User uploads are left alone.
    """
    from . import files as _files

    now = time.time() if now is None else now
    removed = 0
    try:
        names = os.listdir(_files._UPLOAD_DIR)
    except OSError:
        return 0
    for name in names:
        if not name.startswith("hist_"):
            continue
        path = os.path.join(_files._UPLOAD_DIR, name)
        try:
            if now - os.path.getmtime(path) > _SPILL_MAX_AGE:
                os.unlink(path)
                removed += 1
        except OSError:
            pass
    return removed


def _compact_ui_message(message: dict, remaining_budget: list[int]) -> dict:
    item = dict(message)
    content = item.get("content")
    if isinstance(content, str):
        limit = max(2000, min(_UI_HISTORY_TEXT_LIMIT, remaining_budget[0]))
        item["content"] = _truncate_text(content, limit)
        remaining_budget[0] -= min(len(content), limit)
    images = item.get("images")
    if isinstance(images, list):
        kept = []
        omitted = 0
        for image in images:
            image_text = str(image or "")
            if len(image_text) <= _UI_HISTORY_IMAGE_LIMIT and remaining_budget[0] >= len(image_text):
                kept.append(image)
                remaining_budget[0] -= len(image_text)
            elif (url := _spill_inline_image(image_text)):
                kept.append(url)
            else:
                omitted += 1
        item["images"] = kept
        if omitted:
            note = f"[MOSS: omitted {omitted} large inline image(s) for UI responsiveness; use Export for full history.]"
            item["content"] = (str(item.get("content") or "").rstrip() + "\n\n" + note).strip()
            item["imagesOmitted"] = omitted
    parts = item.get("parts")
    if isinstance(parts, list):
        compact_parts = []
        for part in parts:
            p = dict(part)
            for key in ("text", "content", "inputSummary"):
                if isinstance(p.get(key), str):
                    limit = max(2000, min(_UI_HISTORY_TEXT_LIMIT, remaining_budget[0]))
                    p[key] = _truncate_text(p[key], limit)
                    remaining_budget[0] -= min(len(part.get(key) or ""), limit)
            compact_parts.append(p)
        item["parts"] = compact_parts
    return item


def _compact_ui_history(result: dict) -> dict:
    if not result.get("success"):
        return result
    budget = [_UI_HISTORY_TOTAL_LIMIT]
    compacted = [_compact_ui_message(m, budget) if isinstance(m, dict) else m for m in (result.get("messages") or [])]
    out = dict(result)
    out["messages"] = compacted
    out["uiCompacted"] = budget[0] <= 0 or any(m.get("imagesOmitted") for m in compacted if isinstance(m, dict))
    return out


@router.get("/api/agent/sessions")
async def list_sessions(
    request: Request,
    include_dead: bool = Query(default=False),
    harness: str = Query(default=""),
    force_refresh: bool = Query(default=False),
):
    if force_refresh is True:
        from ..services.agents.discovery import refresh_agent_session_cache
        from ..agent_bridge import default_registry
        if harness.strip() not in default_registry.names():
            return JSONResponse({"error": "A valid harness is required for refresh"}, status_code=400)
        await asyncio.to_thread(refresh_agent_session_cache, harness.strip())
    return JSONResponse(await asyncio.to_thread(
        list_agent_sessions,
        current_user(request),
        include_dead,
        harness.strip() or None,
    ))


@router.get("/api/agent/sessions/{session_id}")
async def get_session(session_id: str, request: Request, harness: str = Query(default="")):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness)
    if not meta:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    return JSONResponse(meta)


@router.post("/api/agent/sessions/{session_id}/compact")
async def compact_session(session_id: str, request: Request, harness: str = Query(default="")):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness.strip() or None)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    if not can_write_session(meta, current_user(request)):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    kind = meta.get("harness") or meta.get("kind")
    if kind not in {"claude", "agy", "hermes"} or not meta.get("alive"):
        return JSONResponse({"success": False, "error": "Native compact is not supported for this session"}, status_code=409)
    tmux = (meta.get("tmuxPaneId") if kind in {"agy", "hermes"} else None) or meta.get("tmuxSession") or meta.get("inTmux")
    if not tmux:
        return JSONResponse({"success": False, "error": "Compact is currently available for TUI sessions only"}, status_code=409)
    status = await asyncio.to_thread(get_agent_status, session_id, kind)
    if status.get("status") != "idle":
        return JSONResponse({"success": False, "error": "Wait until the session is idle before compacting"}, status_code=409)
    from ..sessions.tmux_input import send_tmux_prompt
    compact_cmd = "/compress" if kind == "hermes" else "/compact"
    result = await asyncio.to_thread(send_tmux_prompt, tmux, compact_cmd)
    result["sessionId"] = session_id
    result["accepted"] = bool(result.get("success"))
    return JSONResponse(result, status_code=202 if result.get("success") else 409)


@router.get("/api/agent/sessions/{session_id}/context")
async def session_context(session_id: str, request: Request, harness: str = Query(default="")):
    """Resolve current agent identity and dynamic project-group context.

    Group membership is calculated on every call rather than copied into the
    launch environment, so moving a running session between groups is visible
    on its next prompt/tool call.
    """
    meta = await asyncio.to_thread(get_agent_session, session_id, harness.strip() or None)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    user = current_user(request)
    if not can_read_session(meta, user):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    identity = {
        key: meta.get(key) for key in (
            "sessionId", "localSessionId", "globalSessionId", "harness", "kind",
            "tmuxSession", "inTmux", "cwd", "ownerUserId", "ownerUsername",
            "forkParentSessionId", "forkedFrom",
        ) if meta.get(key) not in (None, "")
    }
    # Legacy discovery records may omit owner fields even though access was
    # authorized above. Report the authenticated context rather than "unknown".
    identity.setdefault("ownerUserId", user.user_id)
    identity.setdefault("ownerUsername", user.username)
    groups = await asyncio.to_thread(session_group_context, user, meta)
    return JSONResponse({
        "success": True,
        "identity": identity,
        "sessionId": identity.get("localSessionId") or identity.get("sessionId"),
        "groups": groups,
        "group": groups[0] if groups else None,
        "groupSemantics": "MOSS sidebar project groups; distinct from collaboration rooms",
    })


@router.patch("/api/agent/sessions/{session_id}/name")
async def rename_session(session_id: str, request: Request, harness: str = Query(default="")):
    """Set or clear this user's display name for a session.

    The name is a per-user label only. The tmux session keeps its own name
    because that name is part of the session id, and renaming it would orphan
    the ownership records, pins, archives and attention rows keyed by that id.
    """
    meta = await asyncio.to_thread(get_agent_session, session_id, harness)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    user = current_user(request)
    if not can_read_session(meta, user):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    body = await _json_body(request)
    try:
        name = await asyncio.to_thread(set_session_name, user, session_id, str(body.get("name") or ""))
    except ValueError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"success": True, "name": name})


@router.get("/api/agent/sessions/{session_id}/history")
async def history(session_id: str, request: Request, limit: int = Query(default=200, ge=0), offset: int = Query(default=0, ge=0), harness: str = Query(default="")):
    meta = get_cached_agent_session(session_id, harness)
    if not meta and session_id.startswith("tmux:"):
        # Recover only lightweight live cards; no all-history discovery scan.
        from ..services.agents.discovery import _fast_tmux_fallback
        cards = await asyncio.get_running_loop().run_in_executor(
            _HISTORY_EXECUTOR, _fast_tmux_fallback, harness
        )
        meta = next((card for card in cards if card.get("sessionId") == session_id), None)
    if not meta:
        # Never launch full harness discovery from this high-frequency endpoint.
        # On a busy shared host that can take minutes and exhaust every history
        # worker. The sessions poll warms this cache; clients may retry shortly.
        return JSONResponse(
            {"error": "Session index is still warming; retry shortly", "retryable": True},
            status_code=503,
            headers={"Retry-After": "1"},
        )
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    result = await asyncio.get_running_loop().run_in_executor(
        _HISTORY_EXECUTOR, get_agent_history_from_meta, meta, limit, offset
    )
    result = _compact_ui_history(result)
    if result.get("success"):
        if meta.get("continuedFrom") == session_id:
            # Served from the live successor of the requested id; say so, so the
            # client re-targets instead of treating it as a wrong transcript.
            result["continuedFrom"] = session_id
        return JSONResponse(result)
    status = 503 if result.get("retryable") else 404
    headers = {"Retry-After": "1"} if status == 503 else None
    return JSONResponse({"error": result.get("error"), "retryable": bool(result.get("retryable"))}, status_code=status, headers=headers)


def _claude_parent_meta(session_id: str, harness: str, request: Request):
    """Readable Claude session meta plus its transcript path, or an error response."""
    meta = get_cached_agent_session(session_id, harness or "claude")
    if not meta:
        return None, None, JSONResponse({"error": "Session index is still warming; retry shortly", "retryable": True},
                                        status_code=503, headers={"Retry-After": "1"})
    if not can_read_session(meta, current_user(request)):
        return None, None, JSONResponse({"error": "Forbidden"}, status_code=403)
    if str(meta.get("harness") or meta.get("kind") or "") != "claude":
        return meta, None, None
    from ..sessions.claude_history import get_jsonl_path
    return meta, get_jsonl_path(session_id, str(meta.get("cwd") or "")), None


def _is_codex(meta: dict | None) -> bool:
    return str((meta or {}).get("harness") or (meta or {}).get("kind") or "") == "codex"


def _is_agy(meta: dict | None) -> bool:
    return str((meta or {}).get("harness") or (meta or {}).get("kind") or "") == "agy"


def _background_meta(session_id: str, harness: str, request: Request):
    """Like _claude_parent_meta, plus transcript/rollout paths for Codex and Antigravity sessions."""
    meta, jsonl_path, error = _claude_parent_meta(session_id, harness, request)
    if not error and _is_agy(meta):
        jsonl_path = str(meta.get("jsonlPath") or "") or None
    elif not error and _is_codex(meta):
        jsonl_path = str(meta.get("jsonlPath") or "") or None
        tmux_name = str(meta.get("tmuxSession") or meta.get("inTmux") or "")
        if not tmux_name and session_id.startswith("tmux:"):
            tmux_name = session_id[5:]
        if tmux_name and (session_id.startswith("tmux:") or not jsonl_path or not os.path.isfile(jsonl_path)):
            # A pane-addressed session has no rollout in its card, and /new moves
            # the pane to a new file: ask the pane's own open files.
            from ..agent_bridge.harnesses.codex import CodexHarness
            linked = CodexHarness._linked_jsonl_session_for_tmux(tmux_name, exact=True) or {}
            jsonl_path = str(linked.get("jsonlPath") or "") or jsonl_path
            meta = {**meta, "pid": meta.get("pid") or linked.get("pid"), "alive": meta.get("alive")}
        if meta.get("alive") and not meta.get("pid"):
            from ..sessions.processes import resolve_codex_pid_for_tmux
            cpid = resolve_codex_pid_for_tmux(str(meta.get("tmuxPaneId") or tmux_name or ""))
            if cpid > 0:
                meta = {**meta, "pid": cpid}
    return meta, jsonl_path, error


@router.get("/api/agent/sessions/{session_id}/subagents")
async def list_session_subagents(session_id: str, request: Request, harness: str = Query(default="")):
    """Read-only list of the subagents a Claude, Codex, or Antigravity session spawned."""
    meta, jsonl_path, error = _background_meta(session_id, harness, request)
    if error:
        return error
    alive = bool(meta.get("alive"))
    if _is_agy(meta):
        from ..background_tasks import list_agy_subagents
        rows = await asyncio.get_running_loop().run_in_executor(
            _HISTORY_EXECUTOR, list_agy_subagents, jsonl_path, alive
        )
        return JSONResponse({"success": True, "sessionId": session_id, "subagents": rows})
    if _is_codex(meta):
        from ..background_tasks import list_codex_subagents
        rows = await asyncio.get_running_loop().run_in_executor(
            _HISTORY_EXECUTOR, list_codex_subagents, jsonl_path, alive
        )
        return JSONResponse({"success": True, "sessionId": session_id, "subagents": rows})
    from ..subagents import list_subagents
    pid = int(meta.get("pid") or 0) if alive else 0
    rows = await asyncio.get_running_loop().run_in_executor(
        _HISTORY_EXECUTOR,
        lambda: list_subagents(jsonl_path, pid) if alive else list_subagents(jsonl_path, pid, alive=False),
    )
    return JSONResponse({"success": True, "sessionId": session_id, "subagents": rows})


@router.get("/api/agent/sessions/{session_id}/background")
async def list_session_background(session_id: str, request: Request, harness: str = Query(default="")):
    """Read-only list of the background shell tasks a Claude, Codex, or Antigravity session started."""
    meta, jsonl_path, error = _background_meta(session_id, harness, request)
    if error:
        return error
    from ..background_tasks import list_agy_background, list_background_tasks, list_codex_background
    alive = bool(meta.get("alive"))
    pid = int(meta.get("pid") or 0) if alive else 0
    lister = list_codex_background if _is_codex(meta) else (list_agy_background if _is_agy(meta) else list_background_tasks)
    rows = await asyncio.get_running_loop().run_in_executor(_BACKGROUND_EXECUTOR, lister, jsonl_path, alive, pid)
    return JSONResponse({"success": True, "sessionId": session_id, "tasks": rows})


@router.get("/api/agent/sessions/{session_id}/background/{task_id}/output")
async def background_output(session_id: str, task_id: str, request: Request,
                            tail: int = Query(default=16384, ge=1), harness: str = Query(default="")):
    """Tail of one background task's output file."""
    meta, jsonl_path, error = _background_meta(session_id, harness, request)
    if error:
        return error
    from ..background_tasks import read_agy_output, read_codex_output, read_output
    if _is_codex(meta):
        result = await asyncio.get_running_loop().run_in_executor(
            _BACKGROUND_EXECUTOR, read_codex_output, jsonl_path, task_id, tail
        )
    elif _is_agy(meta):
        result = await asyncio.get_running_loop().run_in_executor(
            _BACKGROUND_EXECUTOR, read_agy_output, jsonl_path, task_id, tail
        )
    else:
        pid = int(meta.get("pid") or 0) if meta.get("alive") else 0
        result = await asyncio.get_running_loop().run_in_executor(
            _BACKGROUND_EXECUTOR, read_output, jsonl_path, task_id, tail, pid
        )
    if result is None:
        return JSONResponse({"error": "Task not found"}, status_code=404)
    return JSONResponse({"success": True, **result})


@router.get("/api/agent/sessions/{session_id}/subagents/{agent_id}/history")
async def subagent_history(session_id: str, agent_id: str, request: Request,
                           limit: int = Query(default=200, ge=0), offset: int = Query(default=0, ge=0),
                           harness: str = Query(default="")):
    """Read-only transcript of one subagent, shaped like the session history endpoint."""
    meta, jsonl_path, error = _background_meta(session_id, harness, request)
    if error:
        return error
    if _is_agy(meta):
        from ..background_tasks import agy_subagent_history
        result = await asyncio.get_running_loop().run_in_executor(
            _HISTORY_EXECUTOR, agy_subagent_history, jsonl_path, agent_id, limit, offset
        )
    elif _is_codex(meta):
        from ..background_tasks import codex_subagent_history
        result = await asyncio.get_running_loop().run_in_executor(
            _HISTORY_EXECUTOR, codex_subagent_history, jsonl_path, agent_id, limit, offset
        )
    else:
        from ..subagents import subagent_history as read_history
        result = await asyncio.get_running_loop().run_in_executor(
            _HISTORY_EXECUTOR, read_history, jsonl_path, agent_id, limit, offset)
    if result is None:
        return JSONResponse({"error": "Subagent not found"}, status_code=404)
    out = _compact_ui_history({"success": True, "sessionId": session_id, "agentId": agent_id, **result})
    return JSONResponse(out)


@router.get("/api/agent/sessions/{session_id}/export")
async def export_history(
    session_id: str,
    request: Request,
    harness: str = Query(default=""),
    format: str = Query(default="markdown"),
    compact: bool = Query(default=False),
    start_turn: int | None = Query(default=None, ge=1),
    end_turn: int | None = Query(default=None, ge=1),
):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness)
    if not meta:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(export_agent_history, session_id, harness, format, compact, start_turn, end_turn)
    if not result.get("success"):
        return JSONResponse({"error": result.get("error")}, status_code=404)
    headers = {"Content-Disposition": f'attachment; filename="{result["filename"]}"'}
    return Response(result["content"], media_type=result["mediaType"], headers=headers)


@router.get("/api/agent/sessions/{session_id}/turns")
async def list_suixinda_turns(session_id: str, request: Request, harness: str = Query(default="")):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness)
    if not meta:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(list_agent_turns, session_id, harness)
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.post("/api/agent/sessions/{session_id}/suixinda")
async def export_suixinda(
    session_id: str,
    request: Request,
    harness: str = Query(default=""),
    start_turn: int | None = Query(default=None, ge=1),
    end_turn: int | None = Query(default=None, ge=1),
):
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    turn_indices = None
    if isinstance(body, dict):
        raw = body.get("turnIndices") or body.get("turn_indices")
        if isinstance(raw, list):
            turn_indices = [int(i) for i in raw if str(i).strip().lstrip("-").isdigit()]
    meta = await asyncio.to_thread(get_agent_session, session_id, harness)
    if not meta:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(
        export_agent_suixinda, session_id, harness, start_turn, end_turn, turn_indices
    )
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.get("/api/agent/history-store/status")
async def history_store_status():
    if not _bool_env("MOSS_SESSION_HISTORY_STORE_ENABLED", False):
        return JSONResponse({
            "enabled": False,
            "error": "history store disabled",
            "owners": [],
            "sessionCount": 0,
            "messageCount": 0,
            "lastSync": {"status": "disabled"},
        })
    try:
        return JSONResponse(await asyncio.to_thread(get_store_status))
    except Exception as exc:
        return JSONResponse({
            "enabled": True,
            "error": str(exc),
            "owners": [],
            "sessionCount": 0,
            "messageCount": 0,
            "lastSync": {"status": "error", "error": str(exc)},
        })


@router.post("/api/agent/history-store/sync")
async def history_store_sync():
    if not _bool_env("MOSS_SESSION_HISTORY_STORE_ENABLED", False):
        return JSONResponse({"success": False, "enabled": False, "error": "history store disabled"}, status_code=503)
    from ..services.session_history_store import sync_and_snapshot
    result = await asyncio.to_thread(sync_and_snapshot)
    return JSONResponse(result, status_code=200 if result.get("success") else 500)


@router.post("/api/agent/sessions/{session_id}/send")
async def send(session_id: str, request: Request, harness: str = Query(default=""), shareLink: str = Query(default="")):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    user = current_user(request)
    allowed = can_write_session(meta, user)
    if not allowed and shareLink:
        from ..ownership import get_session_share_link
        link = get_session_share_link(shareLink)
        if link and link.get("sessionId") == session_id and link.get("permission") == "write":
            allowed = True
    if not allowed:
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    body = await _json_body(request)
    message = (body.get("message") or body.get("text") or "").strip()
    if not message:
        return JSONResponse({"success": False, "error": "Empty message"}, status_code=400)
    effective_harness = meta.get("harness") or harness or ""
    client_message_id = str(body.get("clientMessageId") or "")
    from ..services import send_dedupe
    dedupe_keys = send_dedupe.keys(user.user_id, session_id, effective_harness, message, client_message_id)
    accepted, duplicate = send_dedupe.claim(dedupe_keys)
    if not accepted:
        return JSONResponse(duplicate)
    request_id = str(body.get("requestId") or body.get("messageId") or ("msg_" + uuid.uuid4().hex[:20]))
    sender_session_id = str(body.get("senderSessionId") or body.get("fromSessionId") or "")
    reply_to = str(body.get("replyTo") or "")
    envelope = f"[MOSS message id={request_id} from={sender_session_id or user.username}{(' replyTo=' + reply_to) if reply_to else ''}]"
    delivered_message = f"{envelope}\n{message}" if sender_session_id or reply_to else message
    try:
        result = await asyncio.to_thread(send_agent_message, session_id, delivered_message, harness)
    except Exception as e:
        result = {"success": False, "error": str(e)}
    if result.get("success"):
        send_dedupe.complete(dedupe_keys, result)
    else:
        send_dedupe.release(dedupe_keys)
    message_record = await asyncio.to_thread(
        add_message, owner_id=user.user_id, request_id=request_id,
        sender_session_id=sender_session_id, recipient_session_id=session_id,
        body=message, reply_to=reply_to,
        status="delivered" if result.get("success") else "failed",
    )
    result = {**result, "messageId": request_id, "senderSessionId": sender_session_id, "replyTo": reply_to, "mailboxMessageId": message_record.get("message_id")}
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.delete("/api/agent/sessions/{session_id}")
async def delete(session_id: str, request: Request, harness: str = Query(default="")):
    user = current_user(request)
    audit_lifecycle("delete-agent-start", user, request, sessionId=session_id, harness=harness)
    result = await asyncio.to_thread(kill_agent_session, session_id, user, harness)
    audit_lifecycle(
        "delete-agent-finish",
        user,
        request,
        sessionId=session_id,
        harness=harness,
        success=bool(result.get("success")),
        error=result.get("error", ""),
        tmux=result.get("tmuxSession") or result.get("tmux") or "",
    )
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.post("/api/agent/sessions/{session_id}/interrupt")
async def interrupt(session_id: str, request: Request, harness: str = Query(default=""), shareLink: str = Query(default="")):
    meta = await asyncio.to_thread(get_agent_session, session_id, harness)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    allowed = can_write_session(meta, current_user(request))
    if not allowed and shareLink:
        from ..ownership import get_session_share_link
        link = get_session_share_link(shareLink)
        if link and link.get("sessionId") == session_id and link.get("permission") == "write":
            allowed = True
    if not allowed:
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(interrupt_agent_session, session_id, meta.get("harness") or harness or None)
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.get("/api/agent/sessions/{session_id}/status")
async def status(session_id: str, request: Request, harness: str = Query(default="")):
    # This endpoint is polled frequently. Keep it a pure in-memory hot path:
    # submitting even a cache lookup to asyncio's shared worker pool can wait
    # minutes when discovery workers are blocked by host process pressure.
    meta = get_cached_agent_session(session_id, harness)
    if not meta:
        return JSONResponse({"error": "Session status cache is warming"}, status_code=503)
    if not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    effective_harness = str(meta.get("harness") or meta.get("kind") or harness or "")
    from ..core.state import (
        global_activity,
        global_activity_bg,
        global_activity_detail,
        global_activity_started_at,
    )
    from ..sessions.pane_state import cached_tmux_waiting
    activity_key = f"{effective_harness}:{session_id}"
    activity = global_activity.get(activity_key)
    pane = str(meta.get("tmuxSession") or meta.get("inTmux") or (session_id[5:] if session_id.startswith("tmux:") else ""))
    pane_id = str(meta.get("tmuxPaneId") or "")
    if activity is None and (pane or pane_id):
        # A pane-addressed id ("tmux:name" or "tmux:hermes:%N") is not the key the
        # activity monitor files the pane under; borrow the live session's state.
        from ..services.agents.discovery import discover_agent_sessions_cached
        for other in discover_agent_sessions_cached(effective_harness or None):
            if not other.get("alive"):
                continue
            if (pane_id and other.get("tmuxPaneId") == pane_id) or (pane and pane in (other.get("tmuxSession"), other.get("inTmux"))):
                other_key = f"{effective_harness}:{other.get('sessionId')}"
                seen = global_activity.get(other_key)
                if seen:
                    activity = seen
                    activity_key = other_key
                    break
    activity_detail = global_activity_detail.get(activity_key, "")
    activity_started_at = global_activity_started_at.get(activity_key, "")
    bg_counts = dict(global_activity_bg.get(activity_key) or {})
    waiting_target = (meta.get("tmuxPaneId") if effective_harness in {"agy", "hermes"} else None) or meta.get("tmuxSession") or meta.get("inTmux")
    waiting = cached_tmux_waiting(waiting_target) or (cached_tmux_waiting(meta.get("tmuxSession") or meta.get("inTmux")) if effective_harness in {"agy", "hermes"} else None) or {"waiting": False}
    if effective_harness == "agy":
        meta_waiting = meta.get("waiting")
        if isinstance(meta_waiting, dict) and meta_waiting.get("waiting") and not waiting.get("waiting"):
            waiting = dict(meta_waiting)
    tmux_session = meta.get("tmuxSession") or meta.get("inTmux")
    recovery = None
    if effective_harness in {"claude", "codex"} and tmux_session:
        from ..services.codex_recovery import claude_transient_recovery, codex_429_recovery
        manager = claude_transient_recovery if effective_harness == "claude" else codex_429_recovery
        recovery = manager.status_for(tmux_session)
    runtime_status = "waiting_for_input" if waiting.get("waiting") else (activity or "idle")
    if effective_harness == "agy" and not waiting.get("waiting"):
        if not bg_counts and meta.get("alive") and not session_id.startswith("tmux:"):
            from .activity import session_background_activity
            ab = session_background_activity(meta, session_id, "agy", str(tmux_session or ""))
            if ab["background"] or ab["subagents"]:
                if ab["detail"] and not activity_detail:
                    activity_detail = ab["detail"]
                bg_counts = {
                    "background": int(ab["background"]),
                    "subagents": int(ab["subagents"]),
                }
        agent_state = str(meta.get("agentState") or "")
        if agent_state in {"working", "tool_use", "initializing"}:
            runtime_status = "busy"
        elif runtime_status != "busy" and (bg_counts.get("background") or bg_counts.get("subagents")):
            runtime_status = "background"
        elif agent_state == "idle" and activity is None:
            runtime_status = "idle"
    elif effective_harness == "hermes" and not waiting.get("waiting"):
        from ..agent_bridge.hermes import hermes_background_activity, is_session_turn_active
        db_path = str(meta.get("hermesDbPath") or "")
        if db_path and not session_id.startswith("tmux:"):
            hb = hermes_background_activity(db_path, session_id)
            if hb["compressing"] or is_session_turn_active(db_path, session_id):
                runtime_status = "busy"
            elif hb["background"] or hb["subagents"]:
                if runtime_status != "busy":
                    runtime_status = "background"
            if hb["background"] or hb["subagents"] or hb["compressing"]:
                if hb["detail"] and not activity_detail:
                    activity_detail = hb["detail"]
                bg_counts = {
                    "background": int(hb["background"]),
                    "subagents": int(hb["subagents"]),
                }
        if runtime_status != "busy" and str(meta.get("agentState") or "") == "working":
            runtime_status = "busy"
    elif effective_harness in {"claude", "codex"} and not waiting.get("waiting"):
        if not bg_counts and meta.get("alive") and not session_id.startswith("tmux:"):
            from .activity import session_background_activity
            cb = session_background_activity(meta, session_id, effective_harness, str(tmux_session or ""))
            if cb["background"] or cb["subagents"]:
                if runtime_status != "busy":
                    runtime_status = "background"
                if cb["detail"] and not activity_detail:
                    activity_detail = cb["detail"]
                bg_counts = {
                    "background": int(cb["background"]),
                    "subagents": int(cb["subagents"]),
                }
        elif runtime_status != "busy" and (bg_counts.get("background") or bg_counts.get("subagents")):
            runtime_status = "background"
    queued = 0
    # Headless Claude has no tmux/activity entry. Its bounded process registry is
    # the authoritative busy signal; otherwise callers can attempt --resume
    # while the preceding turn is still committing its conversation.
    if effective_harness == "claude":
        from ..services import claude_headless
        if claude_headless.is_headless_session(session_id):
            runtime_status = "busy" if claude_headless.running_pid(session_id) else "idle"
            queued = claude_headless.queued_count(session_id)
    elif effective_harness == "codex":
        from ..services import codex_headless
        if codex_headless.is_headless_session(session_id):
            runtime_status = "busy" if codex_headless.running_pid(session_id) else "idle"
    if recovery and recovery.get("status") in {"detected", "retrying", "exhausted", "send_failed"}:
        runtime_status = "rate_limited"
    result = {
        "success": True,
        "sessionId": session_id,
        "harness": effective_harness,
        "kind": effective_harness,
        "status": runtime_status,
        "activityDetail": activity_detail,
        "activityStartedAt": activity_started_at,
        "backgroundRunning": int(bg_counts.get("background") or 0),
        "subagentRunning": int(bg_counts.get("subagents") or 0),
        "waiting": waiting,
        "tmuxSession": tmux_session,
        "recovery": recovery,
        "queuedCount": queued,
    }
    return JSONResponse(result)


@router.get("/api/agent/sessions/{session_id}/shares")
async def list_shares(session_id: str, request: Request, harness: str = Query(default="")):
    result = await asyncio.to_thread(list_agent_session_shares, session_id, current_user(request), harness.strip() or None)
    return JSONResponse(result, status_code=200 if result.get("success") else 403 if result.get("error") == "Forbidden" else 404)


@router.post("/api/agent/sessions/{session_id}/share-links")
async def create_share_link(session_id: str, request: Request, harness: str = Query(default="")):
    body = await _json_body(request)
    result = await asyncio.to_thread(
        create_agent_session_share_link,
        session_id,
        current_user(request),
        harness.strip() or None,
        bool(body.get("frozen", False)),
        str(body.get("permission") or "read"),
    )
    status = 200 if result.get("success") else 403 if result.get("error") == "Forbidden" else 400
    return JSONResponse(result, status_code=status)


@router.post("/api/agent/sessions/{session_id}/shares")
async def add_share(session_id: str, request: Request, harness: str = Query(default="")):
    body = await _json_body(request)
    user = current_user(request)
    mode = str(body.get("mode") or "session").strip().lower()
    request_id = str(body.get("requestId") or "").strip()[:128]
    target = body.get("username") or body.get("userId") or ""
    permission = body.get("permission") or "read"
    # Share and standalone fork requests must not collide. Target and role
    # belong in the key: a retry cannot replay another recipient's grant.
    key = _fork_dedupe_key(user.user_id, session_id, harness, "share:" + str(target), request_id, mode + ":" + str(permission)) if request_id and mode == "fork" else ""
    async def operation():
        result = await asyncio.to_thread(
            share_agent_session, session_id, user, target, permission,
            harness.strip() or None, mode=mode,
        )
        if request_id:
            result["requestId"] = request_id
        return result
    result = await _fork_singleflight(key, operation)
    status = 200 if result.get("success") else 403 if result.get("error") == "Forbidden" else 400
    return JSONResponse(result, status_code=status)


@router.api_route("/api/agent/sessions/{session_id}/shares/{target_user_id:path}", methods=["PUT", "PATCH"])
async def update_share(session_id: str, target_user_id: str, request: Request, harness: str = Query(default="")):
    body = await _json_body(request)
    result = await asyncio.to_thread(
        update_agent_session_share,
        session_id,
        current_user(request),
        target_user_id,
        body.get("permission") or body.get("role") or "read",
        harness.strip() or None,
    )
    if result.get("success"):
        status = 200
    elif result.get("error") == "Forbidden":
        status = 403
    elif result.get("error") in ("Session not found", "Share not found"):
        status = 404
    else:
        status = 400
    return JSONResponse(result, status_code=status)


@router.delete("/api/agent/sessions/{session_id}/shares/{target_user_id:path}")
async def delete_share(session_id: str, target_user_id: str, request: Request, harness: str = Query(default="")):
    result = await asyncio.to_thread(
        unshare_agent_session,
        session_id,
        current_user(request),
        target_user_id,
        harness.strip() or None,
    )
    return JSONResponse(result, status_code=200 if result.get("success") else 403 if result.get("error") == "Forbidden" else 404)


@router.get("/api/share-links/{token}/capture")
async def capture_shared_pane(token: str, lines: int = Query(default=120, ge=1, le=300)):
    from ..ownership import get_session_share_link
    from ..sessions.tmux_sessions import capture_tmux_session
    link = get_session_share_link(token)
    if not link:
        return JSONResponse({"success": False, "error": "Share link not found"}, status_code=404)
    # A terminal contains live content outside a frozen snapshot. Require
    # explicit write access; never expose shell access from a read-only token.
    if link.get("permission") != "write" or link.get("frozen"):
        return JSONResponse({"success": False, "error": "Live tmux requires a non-frozen write share"}, status_code=403)
    meta = await asyncio.to_thread(get_agent_session, link.get("sessionId") or "", link.get("harness"))
    name = str((meta or {}).get("tmuxSession") or (meta or {}).get("inTmux") or "")
    if not name:
        return JSONResponse({"success": False, "error": "This session has no tmux pane"}, status_code=404)
    result = await asyncio.to_thread(capture_tmux_session, name, lines)
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.get("/api/share-links/{token}/session")
async def get_shared_link_session(token: str):
    result = await asyncio.to_thread(get_agent_session_by_share_link, token)
    if not result.get("success"):
        return JSONResponse({"error": result.get("error")}, status_code=404)
    return JSONResponse(result)


@router.post("/api/agent/sessions/{session_id}/fork")
async def fork_session(session_id: str, request: Request, harness: str = Query(default="")):
    body = await _json_body(request)
    user = current_user(request)
    request_id = str(body.get("requestId") or "").strip()[:128]
    fork_harness = str(body.get("forkHarness") or "").strip() or None
    fork_mode = str(body.get("forkMode") or "").strip() or None
    dedupe_key = _fork_dedupe_key(user.user_id, session_id, harness, fork_harness or "", request_id, fork_mode or "") if request_id else ""
    async def operation():
        result = await asyncio.to_thread(
            fork_agent_session, user, session_id, harness.strip() or None,
            str(body.get("name") or "").strip() or None,
            str(body.get("prompt") or "").strip() or None,
            fork_harness, fork_mode,
        )
        if request_id:
            result["requestId"] = request_id
        return result
    result = await _fork_singleflight(dedupe_key, operation)
    status = 200 if result.get("success") else (403 if result.get("error") == "Forbidden" else 400)
    return JSONResponse(result, status_code=status)


@router.post("/api/agent/sessions/{session_id}/attach-terminal")
async def attach_terminal(session_id: str, request: Request, harness: str = Query(default="")):
    """Resume a headless claude/codex session in a tmux TUI (same session id)
    so Remote and Keys work; the inverse of convert-to-headless."""
    user = current_user(request)
    audit_lifecycle("attach-terminal-start", user, request, sessionId=session_id, harness=harness)
    from ..services.harness_modes import attach_terminal as _attach_terminal

    result = await asyncio.to_thread(_attach_terminal, session_id, harness.strip() or None, user)
    audit_lifecycle("attach-terminal-finish", user, request, sessionId=session_id, harness=harness,
                    success=bool(result.get("success")), error=result.get("error", ""))
    status = 200 if result.get("success") else (403 if result.get("error") == "Forbidden" else 400)
    return JSONResponse(result, status_code=status)


@router.post("/api/agent/sessions/{session_id}/convert-to-headless")
async def convert_to_headless(session_id: str, request: Request, harness: str = Query(default="")):
    """Convert a live TUI session to headless (RPC) mode.

    The TUI process is torn down (flushing its history jsonl) and the session
    is resumed/adopted as headless with the same underlying session id, so the
    conversation continues seamlessly through MOSS. Supported for pi, claude,
    and codex; the conversion layer is generic for future harnesses.
    """
    body = await _json_body(request)
    user = current_user(request)
    audit_lifecycle("convert-headless-start", user, request, sessionId=session_id, harness=harness)
    from ..services.headless_converter import convert_to_headless as _convert_to_headless

    result = await asyncio.to_thread(
        _convert_to_headless,
        session_id,
        (harness if isinstance(harness, str) else "").strip() or None,
        user,
        str(body.get("model") or "").strip() or None,
    )
    audit_lifecycle(
        "convert-headless-finish",
        user,
        request,
        sessionId=session_id,
        harness=harness,
        success=bool(result.get("success")),
        error=result.get("error", ""),
        note=result.get("note", ""),
    )
    status = 200 if result.get("success") else (403 if result.get("error") == "Forbidden" else 400)
    return JSONResponse(result, status_code=status)


@router.post("/api/agent/sessions/{session_id}/migrate")
async def migrate_session(session_id: str, request: Request, harness: str = Query(default="")):
    """Migrate a session to a new gateway/key while preserving context.

    Shared-memory migration: extract the session's plain-text conversation
    (skipping encrypted reasoning), switch the owner config to the new
    base_url/api_key/model, and fork a fresh same-harness session from the
    converted artifact. The new session keeps the full context but has no
    history encrypted with the old key.
    """
    body = await _json_body(request)
    user = current_user(request)
    result = await asyncio.to_thread(
        migrate_agent_session,
        user,
        session_id,
        harness.strip() or None,
        str(body.get("baseUrl") or "").strip(),
        str(body.get("apiKey") or "").strip(),
        str(body.get("model") or "").strip(),
        str(body.get("name") or "").strip() or None,
        str(body.get("prompt") or "").strip() or None,
        bool(body.get("killOld", True)),
    )
    status = 200 if result.get("success") else (403 if result.get("error") == "Forbidden" else 400)
    return JSONResponse(result, status_code=status)


@router.get("/api/share-links/{token}/history")
async def get_shared_link_history(
    token: str,
    limit: int = Query(default=200, ge=0),
    offset: int = Query(default=0, ge=0),
):
    result = await asyncio.to_thread(get_agent_history_by_share_link, token, limit, offset)
    if not result.get("success"):
        return JSONResponse({"error": result.get("error")}, status_code=404)
    return JSONResponse(_compact_ui_history(result))


@router.post("/api/agent/sessions")
async def create(request: Request):
    body = await _json_body(request)
    result = await asyncio.to_thread(
        create_agent_session,
        current_user(request),
        body.get("name", "").strip() or None,
        body.get("workDir", "").strip(),
        body.get("resumeSessionId"),
        bool(body.get("dangerousMode", False)),
        body.get("agentType", "claude"),
        body.get("prompt") or None,
        None,
        None,
        bool(body.get("headless", False)),
        _request_base_url(request),
        str(body.get("model") or "").strip() or None,
    )
    return JSONResponse(result, status_code=200 if result.get("success") else 400)
