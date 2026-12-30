"""Verification API router for MOSS.

Provides endpoints to trigger verification, query results, and manage config.
"""

import asyncio
import json
import os
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from ..services.verification import (
    run_verification,
    list_results,
    load_config,
    save_config,
    get_config_for_cwd,
    _DEFAULT_CONFIG,
)
from ..sessions.claude_discovery import discover_sessions, get_session_metadata

router = APIRouter(tags=["verification"])


# ── Request/Response models ──────────────────────────────────────────────────

class VerifyRequest(BaseModel):
    run_tests: Optional[bool] = None
    cwd: Optional[str] = None


class ConfigUpdateRequest(BaseModel):
    cwd_pattern: str
    run_tests: Optional[bool] = None
    block_on_secrets: Optional[bool] = None
    max_deletion_lines: Optional[int] = None


# ── POST /api/verify/{session_id} ───────────────────────────────────────────

@router.post("/api/verify/{session_id}")
async def trigger_verification(session_id: str, body: VerifyRequest = VerifyRequest()):
    """Trigger verification for a session. Gets cwd from session metadata if not provided."""
    # Resolve cwd
    cwd = body.cwd
    if not cwd:
        meta = get_session_metadata(session_id)
        if not meta:
            raise HTTPException(status_code=404, detail="Session not found and no cwd provided.")
        cwd = meta.get("cwd", "")
        if not cwd:
            raise HTTPException(status_code=400, detail="Session has no cwd and none provided.")

    # Build config override
    config = None
    if body.run_tests is not None:
        config = {"run_tests": body.run_tests}

    # Run in thread to avoid blocking the event loop
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None, run_verification, session_id, cwd, config
    )

    return result


# ── GET /api/verify/results ──────────────────────────────────────────────────

@router.get("/api/verify/results")
async def get_results(
    limit: int = Query(default=20, ge=1, le=500),
    verdict: Optional[str] = Query(default=None),
):
    """List verification results. Supports ?limit=20&verdict=fail."""
    if verdict and verdict not in ("pass", "warn", "fail"):
        raise HTTPException(status_code=400, detail="verdict must be pass, warn, or fail")

    results = list_results(limit=limit, verdict=verdict)
    return {"results": results, "count": len(results)}


# ── GET /api/verify/config ───────────────────────────────────────────────────

@router.get("/api/verify/config")
async def get_config():
    """Read the current verification config."""
    return load_config()


# ── POST /api/verify/config ──────────────────────────────────────────────────

@router.post("/api/verify/config")
async def update_config(body: ConfigUpdateRequest):
    """Update verification config by adding/updating a cwd_pattern entry."""
    data = load_config()

    # Build the new pattern entry
    entry = {"cwd_pattern": body.cwd_pattern}
    if body.run_tests is not None:
        entry["run_tests"] = body.run_tests
    if body.block_on_secrets is not None:
        entry["block_on_secrets"] = body.block_on_secrets
    if body.max_deletion_lines is not None:
        entry["max_deletion_lines"] = body.max_deletion_lines

    # Update or append
    patterns = data.get("patterns", [])
    updated = False
    for i, existing in enumerate(patterns):
        if existing.get("cwd_pattern") == body.cwd_pattern:
            patterns[i] = entry
            updated = True
            break
    if not updated:
        patterns.append(entry)

    data["patterns"] = patterns
    save_config(data)

    return {"success": True, "config": data}
