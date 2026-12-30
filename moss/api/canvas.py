"""Session canvas API routes.

The Canvas tab renders the pinned-session board as a pannable graph: nodes are
sessions, edges are collaboration links, and the user's manual layout (positions
+ viewport) is persisted server-side so it survives reloads. Three endpoints:

* ``GET  /api/canvas``          — load the saved canvas
* ``POST /api/canvas/sync``     — rebuild nodes/edges from live sessions, keep
                                  the saved positions where the session still
                                  exists, then persist and return the result
* ``PUT  /api/canvas``          — save the manual layout (name/nodes/edges/
                                  viewport)

Storage is a single JSON document under ``persist/`` (``canvas.json``). Writes
take a module-level lock and write atomically (tmp + rename) so two tabs cannot
interleave a torn file.

Node identity: the frontend keys nodes by ``globalSessionId || id``, so sync
matches on whatever identity fields exist and falls back to reusing the node
slot with the same key. Sessions that vanished keep their node dropped; new
sessions appear at the auto-layout position chosen by the frontend.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(tags=["canvas"])

# Repo root (two levels above moss/api/).
PERSIST_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "persist",
)
CANVAS_FILE = os.path.join(PERSIST_DIR, "canvas.json")
_write_lock = threading.Lock()

# Layout properties the frontend owns; unknown keys are preserved so a newer
# frontend never loses data through an older backend.
_NODE_LAYOUT_KEYS = ("x", "y", "collapsed", "w", "h", "color")
_CANVAS_TOP_KEYS = ("name", "nodes", "edges", "viewport")


def _load_canvas() -> dict[str, Any]:
    try:
        with open(CANVAS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def _save_canvas(canvas: dict[str, Any]) -> None:
    os.makedirs(PERSIST_DIR, exist_ok=True)
    payload = json.dumps(canvas, ensure_ascii=False, indent=2)
    fd, tmp_path = tempfile.mkstemp(dir=PERSIST_DIR, prefix=".canvas-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, CANVAS_FILE)
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _node_key(node: dict[str, Any]) -> str:
    return str(node.get("globalSessionId") or node.get("id") or node.get("sessionId") or "")


def _copy_layout(src: dict[str, Any], dst: dict[str, Any]) -> None:
    for key in _NODE_LAYOUT_KEYS:
        if key in src:
            dst[key] = src[key]


def _sync_from_sessions(sessions: list[dict[str, Any]], saved: dict[str, Any]) -> dict[str, Any]:
    """Rebuild nodes/edges from live sessions, preserving saved positions."""
    by_key: dict[str, dict[str, Any]] = {}
    for node in saved.get("nodes") or []:
        if isinstance(node, dict):
            key = _node_key(node)
            if key:
                by_key[key] = node

    nodes: list[dict[str, Any]] = []
    for session in sessions:
        if not isinstance(session, dict):
            continue
        node = dict(session)
        key = _node_key(node)
        previous = by_key.get(key)
        if previous:
            _copy_layout(previous, node)
        nodes.append(node)

    # Edges reference node keys; keep the ones whose endpoints both still exist.
    live_keys = {_node_key(n) for n in nodes}
    edges = [
        dict(edge)
        for edge in (saved.get("edges") or [])
        if isinstance(edge, dict)
        and str(edge.get("source")) in live_keys
        and str(edge.get("target")) in live_keys
    ]

    canvas = {k: v for k, v in saved.items() if k not in _CANVAS_TOP_KEYS}
    canvas.update(
        {
            "name": saved.get("name") or "Session Canvas",
            "nodes": nodes,
            "edges": edges,
            "viewport": saved.get("viewport") or {"x": 0, "y": 0, "zoom": 1},
            "updatedAt": int(time.time() * 1000),
        }
    )
    return canvas


def _discover_sessions() -> list[dict[str, Any]]:
    """Live agent sessions for sync, matching what the Sessions tab shows.

    Uses the agent-session registry (all harnesses, ownership-filtered for the
    current user) rather than the legacy tmux-only ``discover_sessions``.
    Best-effort: sync must degrade to an empty node list, never fail.
    """
    try:
        from ..services.agents.discovery import list_agent_sessions
        from ..auth import CurrentUser, default_username

        uname = os.environ.get("MOSS_USER", "").strip() or default_username()
        user = CurrentUser(
            user_id=f"user:{uname.lower()}", username=uname, authenticated=True
        )
        return list(list_agent_sessions(user, include_dead=True) or [])
    except Exception:  # noqa: BLE001 - sync must degrade to saved layout
        return []


# Point of monkeypatch for tests (and a stable module-level name).
_discover_sessions = _discover_sessions  # noqa: PLW0127


def _validate_put(body: dict[str, Any]) -> str | None:
    for key in ("name",):
        if key in body and not isinstance(body[key], str):
            return f"'{key}' must be a string"
    for key in ("nodes", "edges"):
        if key in body and not isinstance(body[key], list):
            return f"'{key}' must be an array"
    if "viewport" in body:
        viewport = body["viewport"]
        if not isinstance(viewport, dict):
            return "'viewport' must be an object"
        for axis in ("x", "y", "zoom"):
            if axis in viewport and not isinstance(viewport[axis], (int, float)):
                return f"'viewport.{axis}' must be a number"
    return None


@router.get("/api/canvas")
async def get_canvas() -> JSONResponse:
    canvas = await _thread_load()
    return JSONResponse({"success": True, "canvas": canvas})


@router.post("/api/canvas/sync")
async def sync_canvas() -> JSONResponse:
    with _write_lock:
        saved = await _thread_load()
        try:
            sessions = await _thread_discover()
        except Exception:  # noqa: BLE001 - sync must degrade to saved layout
            sessions = []
        canvas = _sync_from_sessions(sessions, saved)
        try:
            await _thread_save(canvas)
        except OSError as exc:
            return JSONResponse(
                {"success": False, "error": f"canvas persist failed: {exc}"}, status_code=500
            )
    return JSONResponse({"success": True, "canvas": canvas, "sessionCount": len(canvas["nodes"])})


@router.put("/api/canvas")
async def put_canvas(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"success": False, "error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"success": False, "error": "body must be an object"}, status_code=400)
    error = _validate_put(body)
    if error:
        return JSONResponse({"success": False, "error": error}, status_code=400)

    with _write_lock:
        saved = await _thread_load()
        canvas = {k: v for k, v in saved.items() if k not in _CANVAS_TOP_KEYS}
        canvas.update(
            {
                "name": body.get("name") or saved.get("name") or "Session Canvas",
                "nodes": body.get("nodes") if "nodes" in body else (saved.get("nodes") or []),
                "edges": body.get("edges") if "edges" in body else (saved.get("edges") or []),
                "viewport": body.get("viewport") or saved.get("viewport") or {"x": 0, "y": 0, "zoom": 1},
                "updatedAt": int(time.time() * 1000),
            }
        )
        try:
            await _thread_save(canvas)
        except OSError as exc:
            return JSONResponse(
                {"success": False, "error": f"canvas persist failed: {exc}"}, status_code=500
            )
    return JSONResponse({"success": True, "canvas": canvas})


# ---------------------------------------------------------------------------
# asyncio.to_thread wrappers (file IO and subprocess-heavy discovery stay off
# the event loop)
# ---------------------------------------------------------------------------

async def _thread_load() -> dict[str, Any]:
    return await asyncio.to_thread(_load_canvas)


async def _thread_save(canvas: dict[str, Any]) -> None:
    await asyncio.to_thread(_save_canvas, canvas)


async def _thread_discover() -> list[dict[str, Any]]:
    return await asyncio.to_thread(_discover_sessions)
