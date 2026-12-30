"""Model probe and switch routes."""

import asyncio
import os
from fastapi import Request
from fastapi.responses import JSONResponse

from ...auth import current_user
from ...ownership import can_write_session
from ...sessions.tmux_sessions import kill_tmux_session
from ...sessions.ids import _validate_session_id
from ...services.agents.model_probe import probe_harness_models
from ...services.agents.model_switch import hot_switch_agent_model
from ...agent_secrets import get_owner_config, launch_env, set_owner_config
from .common import (
    _recreate_resumed_tmux_unlocked,
    _resumable_target,
    _session_lifecycle_lock,
    _session_owner,
    _start_resumed_tmux_unlocked,
    _tmux_env_value,
    router,
)


@router.post("/api/sessions/{session_id}/models")
async def probe_session_models(session_id: str, request: Request):
    if not _validate_session_id(session_id) and not session_id.startswith("tmux:"):
        return JSONResponse({"success": False, "error": "Invalid session ID"}, status_code=400)
    body = await request.json()
    harness = str(body.get("harness") or "").strip().lower()
    if harness not in {"claude", "codex"}:
        return JSONResponse({"success": False, "error": "harness must be claude or codex"}, status_code=400)
    result = await asyncio.to_thread(
        probe_harness_models,
        session_id,
        current_user(request),
        harness,
        str(body.get("base_url") or body.get("baseUrl") or ""),
        str(body.get("api_key") or body.get("apiKey") or body.get("sk") or ""),
        str(body.get("model") or ""),
        bool(body.get("verify_model") or body.get("verifyModel")),
        "",
        str(body.get("search") or body.get("query") or ""),
    )
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.post("/api/sessions/{session_id}/model-switch")
async def switch_session_model(session_id: str, request: Request):
    if not _validate_session_id(session_id) and not session_id.startswith("tmux:"):
        return JSONResponse({"success": False, "error": "Invalid session ID"}, status_code=400)
    body = await request.json()
    harness = str(body.get("harness") or "").strip().lower()
    if harness not in {"claude", "codex"}:
        return JSONResponse({"success": False, "error": "harness must be claude or codex"}, status_code=400)
    model = str(body.get("model") or "").strip()
    if not model:
        return JSONResponse({"success": False, "error": "model is required"}, status_code=400)

    user = current_user(request)
    meta, tmux_name = await _resumable_target(session_id, harness)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    if not can_write_session(meta, user):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    if not tmux_name:
        return JSONResponse({"success": False, "error": "No tmux session found"}, status_code=400)

    owner_user_id, _owner_username = _session_owner(meta, user)
    old_config = get_owner_config(owner_user_id, harness)
    # The live tmux env (CODEX_BASE_URL/CODEX_API_KEY) carries the gateway and
    # key this session was actually started with, which may differ from the
    # owner-wide config. Preserve it for a model-only switch, otherwise the
    # rewrite swaps the key and breaks the session's encrypted history.
    session_base = _tmux_env_value(tmux_name, "CODEX_BASE_URL") if harness == "codex" else ""
    session_key = _tmux_env_value(tmux_name, "CODEX_API_KEY") if harness == "codex" else ""
    values = {
        "model": model,
        "base_url": str(body.get("base_url") or body.get("baseUrl") or session_base or old_config.get("base_url") or "").strip(),
        "api_key": str(body.get("api_key") or body.get("apiKey") or session_key or old_config.get("api_key") or "").strip(),
    }
    if harness == "codex":
        values["provider"] = str(body.get("provider") or old_config.get("provider") or "custom").strip()

    preflight = None
    async with _session_lifecycle_lock(session_id):
        if harness in {"claude", "codex"}:
            preflight = await asyncio.to_thread(
                probe_harness_models,
                session_id,
                user,
                harness,
                values["base_url"],
                values["api_key"],
                model,
                True,
                owner_user_id,
            )
            preflight_verified = preflight.get("verifiedModel") == model
            preflight_transient_listed = bool(
                preflight.get("success")
                and preflight.get("preflightTransient")
                and preflight.get("modelListed")
            )
            if not preflight.get("success") or not (preflight_verified or preflight_transient_listed):
                return JSONResponse({
                    "success": False,
                    "error": preflight.get("error") or f"{harness.title()} model preflight failed",
                    "failedStage": "model-preflight",
                    "sessionPreserved": True,
                    "preflight": preflight,
                }, status_code=400)
        try:
            await asyncio.to_thread(set_owner_config, owner_user_id, harness, values)
            await asyncio.to_thread(launch_env, owner_user_id, harness, meta.get("cwd") or os.getcwd())
            restarted = await _recreate_resumed_tmux_unlocked(session_id, meta, user, tmux_name, harness)
        except Exception as exc:
            restarted = {"success": False, "error": str(exc)}
        if not restarted.get("success"):
            await asyncio.to_thread(set_owner_config, owner_user_id, harness, old_config)
            await asyncio.to_thread(launch_env, owner_user_id, harness, meta.get("cwd") or os.getcwd())
            if restarted.get("preservedTmux"):
                restarted.update({
                    "rollbackAttempted": False,
                    "rolledBack": True,
                    "sessionPreserved": True,
                    "rollbackResume": {"success": True, "preservedTmux": tmux_name},
                })
                return JSONResponse(restarted, status_code=500)
            # A failed replacement may have left a partially started tmux
            # behind. Remove it, then restore the original owner config and
            # resume the same persisted session id so a bad target model does
            # not turn a switch failure into a disconnect.
            await asyncio.to_thread(kill_tmux_session, tmux_name)
            await asyncio.sleep(0.5)
            try:
                rollback = await _start_resumed_tmux_unlocked(session_id, meta, user, tmux_name, harness)
            except Exception as exc:  # noqa: BLE001
                rollback = {"success": False, "error": str(exc)}
            restarted["rollbackResume"] = rollback
            restarted["rolledBack"] = bool(rollback.get("success"))
            restarted["sessionPreserved"] = bool(rollback.get("success"))
            return JSONResponse(restarted, status_code=500)

    restarted["model"] = model
    restarted["provider"] = values.get("provider")
    restarted["appliedConfig"] = {
        "base_url": values["base_url"],
        "model": model,
        "has_api_key": bool(values["api_key"]),
    }
    if preflight and preflight.get("preflightTransient"):
        restarted["preflightTransient"] = True
        restarted["preflightWarning"] = preflight.get("warning") or "Model preflight was inconclusive; the listed model was applied."
        if preflight.get("statusCode"):
            restarted["preflightStatusCode"] = preflight.get("statusCode")
    return JSONResponse(restarted)


@router.post("/api/sessions/{session_id}/model-hot-switch")
async def hot_switch_session_model(session_id: str, request: Request):
    if not _validate_session_id(session_id) and not session_id.startswith("tmux:"):
        return JSONResponse({"success": False, "error": "Invalid session ID"}, status_code=400)
    body = await request.json()
    harness = str(body.get("harness") or "").strip().lower()
    model = str(body.get("model") or "").strip()
    if not harness or not model:
        return JSONResponse({"success": False, "error": "harness and model are required"}, status_code=400)
    result = await asyncio.to_thread(
        hot_switch_agent_model,
        session_id,
        current_user(request),
        harness,
        model,
        str(body.get("provider") or ""),
        str(body.get("profile_name") or body.get("profileName") or ""),
    )
    return JSONResponse(result, status_code=200 if result.get("success") else 400)
