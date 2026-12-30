"""Probing which models a harness/provider profile can serve."""

from __future__ import annotations

import re
import time

import requests

from ...agent_secrets import get_owner_config
from ...auth import CurrentUser
from ...providers import EBILL, ModelProtocol
from ...ownership import can_manage_session, can_write_session
from .discovery import get_agent_session


_MODEL_PREFLIGHT_TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}


def _redact_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return value[:4] + "..." + value[-4:]


def _is_pi_agent_model(model_id: str) -> bool:
    return not re.search(
        r"(^|[-_:/])(embed|embedding|rerank|ranker|bge|e5|gte|m3e|asr|tts|ocr|whisper|audio|speech|image)([-_:/]|$)|text-embedding|sentence-transformer|image-generation",
        (model_id or "").lower(),
    )


def _normalized_model_search(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _transient_model_preflight_result(
    *,
    status_code: int,
    harness: str,
    requested_model: str,
    models: list[str],
    discovered: list[str],
    filtered_count: int,
    latency_ms: int,
    base_url: str,
    search: str,
    catalog_searched: bool,
    catalog_total: int,
) -> dict | None:
    """Treat gateway overload as inconclusive when /models listed the model.

    A 503/429 from a tiny real request says the gateway or pool is temporarily
    unavailable; it does not prove the SK or model id is wrong. We only soften
    the failure when the model was advertised by /models so typo/permission
    errors still fail closed.
    """
    if status_code not in _MODEL_PREFLIGHT_TRANSIENT_STATUS:
        return None
    listed = requested_model in models or (
        requested_model in discovered and _is_pi_agent_model(requested_model)
    )
    if not listed:
        return None
    return {
        "success": True,
        "harness": harness,
        "models": models,
        "total": len(discovered),
        "filtered": filtered_count,
        "latencyMs": latency_ms,
        "baseUrl": base_url,
        "verifiedModel": "",
        "modelCallable": False,
        "modelListed": True,
        "search": search,
        "catalogSearched": catalog_searched,
        "catalogTotal": catalog_total,
        "preflightTransient": True,
        "statusCode": status_code,
        "warning": f"Model preflight was inconclusive (HTTP {status_code}); the model is listed by /models.",
    }


def _search_ebill_models(client: requests.Session, api_key: str, query: str, limit: int = 50) -> dict:
    """Search the EBill catalog, restricted to pools visible to this SK."""
    origin = EBILL.origin
    pools_response = client.get(
        f"{origin}/user/api/available-pools",
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=8,
    )
    if pools_response.status_code != 200:
        return {"models": [], "error": f"EBill pool lookup returned HTTP {pools_response.status_code}"}
    pools_payload = pools_response.json()
    pool_names = {
        str(item.get("name") or "").strip()
        for item in pools_payload if isinstance(item, dict) and item.get("name")
    } if isinstance(pools_payload, list) else set()
    if not pool_names:
        return {"models": [], "error": "EBill did not return any pools for this SK"}

    catalog_response = client.get(f"{origin}/admin/api/models", timeout=12)
    if catalog_response.status_code != 200:
        return {"models": [], "error": f"EBill model catalog returned HTTP {catalog_response.status_code}"}
    catalog_payload = catalog_response.json()
    catalog = catalog_payload.get("models", []) if isinstance(catalog_payload, dict) else []
    needle = _normalized_model_search(query)
    matches = []
    for item in catalog if isinstance(catalog, list) else []:
        if not isinstance(item, dict):
            continue
        model_id = str(item.get("model_id") or item.get("model_name") or "").strip()
        item_pools = {str(name).strip() for name in (item.get("pool_names") or []) if str(name).strip()}
        if not model_id or not _is_pi_agent_model(model_id) or not (item_pools & pool_names):
            continue
        normalized = _normalized_model_search(model_id)
        if needle and needle not in normalized:
            continue
        matches.append((
            0 if normalized == needle else 1 if normalized.startswith(needle) else 2,
            -int(item.get("recent_1h_requests") or 0),
            model_id.lower(),
            model_id,
        ))
    matches.sort()
    model_ids = []
    for *_rank, model_id in matches:
        if model_id not in model_ids:
            model_ids.append(model_id)
        if len(model_ids) >= limit:
            break
    return {
        "models": model_ids,
        "total": int(catalog_payload.get("total") or len(catalog)) if isinstance(catalog_payload, dict) else len(catalog),
        "poolCount": len(pool_names),
    }


def probe_harness_models(
    session_id: str,
    user: CurrentUser,
    harness: str,
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    verify_model: bool = False,
    config_owner_user_id: str = "",
    search: str = "",
) -> dict:
    if harness not in {"claude", "codex"}:
        return {"success": False, "error": "Model discovery supports Claude Code and Codex only"}
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if (meta.get("harness") or meta.get("kind")) != harness:
        return {"success": False, "error": f"Session is not a {harness} harness"}
    if not can_manage_session(meta, user) and not can_write_session(meta, user):
        return {"success": False, "error": "Forbidden"}

    owner_user_id = config_owner_user_id or meta.get("ownerUserId") or user.user_id
    return probe_harness_models_list(
        harness=harness,
        base_url=base_url,
        api_key=api_key,
        model=model,
        verify_model=verify_model,
        search=search,
        owner_user_id=owner_user_id,
    )


def probe_harness_models_list(
    harness: str,
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    verify_model: bool = False,
    search: str = "",
    owner_user_id: str = "",
) -> dict:
    """Probe available agent models for a harness from the owner's gateway.

    Session-independent: the Settings panel uses this to populate a model
    dropdown without requiring a live session id.  ``probe_harness_models``
    performs session ownership checks and delegates here.
    """
    if harness not in {"claude", "codex"}:
        return {"success": False, "error": "Model discovery supports Claude Code and Codex only"}
    config = get_owner_config(owner_user_id or "", harness)
    resolved_base_url = (base_url or config.get("base_url") or "").strip()
    submitted_key = (api_key or "").strip()
    resolved_api_key = (
        str(config.get("api_key") or "").strip()
        if not submitted_key or submitted_key == "***" or "..." in submitted_key
        else submitted_key
    )
    if not resolved_base_url:
        return {"success": False, "error": "API base URL is required"}
    if not resolved_api_key:
        return {"success": False, "error": "API key is required"}

    started = time.monotonic()
    try:
        client = requests.Session()
        client.trust_env = False
        response = client.get(
            EBILL.models_url(resolved_base_url),
            headers={"Authorization": f"Bearer {resolved_api_key}"},
            timeout=8,
        )
        if response.status_code != 200:
            return {"success": False, "error": f"GET /models returned HTTP {response.status_code}"}
        payload = response.json()
        raw_models = payload.get("data", []) if isinstance(payload, dict) else []
        # Codex speaks the OpenAI endpoint protocol, Claude speaks Anthropic.
        # ebill /v1/models reports supported_endpoint_types per model; filter so
        # each harness only sees models it can actually call. Codex users also
        # should not be offered Anthropic models even when the proxy advertises
        # openai support for them.
        protocol = ModelProtocol.OPENAI_RESPONSES if harness == "codex" else ModelProtocol.ANTHROPIC_MESSAGES
        endpoint_kind = EBILL.catalog_endpoint_type(protocol)
        discovered = []
        context_windows: dict[str, int] = {}
        for item in raw_models if isinstance(raw_models, list) else []:
            if isinstance(item, dict):
                model_id = str(item.get("id") or item.get("name") or "").strip()
                raw_endpoints = item.get("supported_endpoint_types")
                # A present-but-empty endpoint list means the model is not
                # callable via either protocol (e.g. "...-kiro-decrypt"); filter
                # it out. Only a missing field (older endpoints) stays unfiltered.
                if raw_endpoints is not None:
                    endpoints = [str(e).lower() for e in raw_endpoints]
                    if endpoint_kind not in endpoints:
                        continue
            else:
                model_id = str(item).strip()
            if not model_id:
                continue
            raw_context = next((
                item.get(key) for key in ("context_window", "contextWindow", "max_context_tokens", "maxContextTokens")
                if isinstance(item, dict) and item.get(key) is not None
            ), None)
            try:
                if raw_context is not None and int(raw_context) > 0:
                    context_windows[model_id] = int(raw_context)
            except (TypeError, ValueError):
                pass
            if harness == "codex" and (model_id.lower().startswith("claude") or model_id.lower().startswith("anthropic")):
                continue
            if harness == "claude":
                # ebill exposes claude models under "...-kiro" proxy names; the
                # real request name (what Claude Code actually calls) drops the
                # "-kiro" suffix.
                raw_model_id = model_id
                model_id = EBILL.request_model_id(harness, model_id)
                if raw_model_id in context_windows and model_id != raw_model_id:
                    context_windows[model_id] = context_windows[raw_model_id]
            if model_id and model_id not in discovered:
                discovered.append(model_id)
        models = [model_id for model_id in discovered if _is_pi_agent_model(model_id)]
        filtered_count = len(discovered) - len(models)
        search_query = (search or "").strip()
        catalog_total = 0
        catalog_searched = False
        if search_query:
            if len(_normalized_model_search(search_query)) < 2:
                return {"success": False, "error": "Enter at least 2 letters or digits to search models"}
            # Preserve legacy provider-labelled custom gateways in P1. The
            # canonical core centralizes identity now; credential/profile origin
            # binding is introduced by the opt-in V2 profile migration in P2.
            if EBILL.is_endpoint(resolved_base_url, str(config.get("provider") or "")):
                catalog_searched = True
                catalog_result = _search_ebill_models(client, resolved_api_key, search_query)
                if catalog_result.get("error"):
                    return {
                        "success": False,
                        "error": catalog_result["error"],
                        "failedStage": "catalog-search",
                    }
                models = list(catalog_result.get("models") or [])
                catalog_total = int(catalog_result.get("total") or 0)
            else:
                needle = _normalized_model_search(search_query)
                models = [item for item in models if needle in _normalized_model_search(item)]

        verified_model = ""
        requested_model = (model or "").strip()
        # Surface the session's current model first so switching is obvious.
        # Do this before verify so a callable-but-unlisted model (verified
        # below) is appended at the end rather than reordered.
        if requested_model and requested_model in models:
            models.remove(requested_model)
            models.insert(0, requested_model)
        if harness == "codex" and requested_model and verify_model:
            model_started = time.monotonic()
            model_response = client.post(
                EBILL.api_url(resolved_base_url, ModelProtocol.OPENAI_RESPONSES, "responses"),
                headers={
                    "Authorization": f"Bearer {resolved_api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": requested_model,
                    "input": "Reply with exactly OK.",
                    "max_output_tokens": 16,
                    "stream": False,
                },
                timeout=30,
            )
            try:
                model_payload = model_response.json()
            except ValueError:
                model_payload = None
            model_ok = (
                model_response.status_code == 200
                and isinstance(model_payload, dict)
                and not model_payload.get("error")
                and bool(model_payload.get("output"))
            )
            if not model_ok:
                transient = _transient_model_preflight_result(
                    status_code=model_response.status_code,
                    harness=harness,
                    requested_model=requested_model,
                    models=models,
                    discovered=discovered,
                    filtered_count=filtered_count,
                    latency_ms=int((time.monotonic() - model_started) * 1000),
                    base_url=resolved_base_url,
                    search=search_query,
                    catalog_searched=catalog_searched,
                    catalog_total=catalog_total,
                )
                if transient:
                    return transient
                return {
                    "success": False,
                    "error": f"Model preflight failed (HTTP {model_response.status_code})",
                    "statusCode": model_response.status_code,
                    "failedStage": "model-call",
                    "model": requested_model,
                    "latencyMs": int((time.monotonic() - model_started) * 1000),
                }
            verified_model = requested_model
            if requested_model not in models:
                models.append(requested_model)
        elif harness == "claude" and requested_model and verify_model:
            model_started = time.monotonic()
            model_response = client.post(
                EBILL.api_url(resolved_base_url, ModelProtocol.ANTHROPIC_MESSAGES, "v1/messages"),
                headers={
                    "x-api-key": resolved_api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                json={
                    "model": requested_model,
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "Reply with exactly OK."}],
                },
                timeout=30,
            )
            try:
                model_payload = model_response.json()
            except ValueError:
                model_payload = None
            model_ok = (
                model_response.status_code == 200
                and isinstance(model_payload, dict)
                and not model_payload.get("error")
                and bool(model_payload.get("content"))
            )
            if not model_ok:
                transient = _transient_model_preflight_result(
                    status_code=model_response.status_code,
                    harness=harness,
                    requested_model=requested_model,
                    models=models,
                    discovered=discovered,
                    filtered_count=filtered_count,
                    latency_ms=int((time.monotonic() - model_started) * 1000),
                    base_url=resolved_base_url,
                    search=search_query,
                    catalog_searched=catalog_searched,
                    catalog_total=catalog_total,
                )
                if transient:
                    return transient
                return {
                    "success": False,
                    "error": f"Model preflight failed (HTTP {model_response.status_code})",
                    "statusCode": model_response.status_code,
                    "failedStage": "model-call",
                    "model": requested_model,
                    "latencyMs": int((time.monotonic() - model_started) * 1000),
                }
            verified_model = requested_model
            if requested_model not in models:
                models.append(requested_model)
        if not models and not search_query:
            return {"success": False, "error": f"/models returned {len(discovered)} models but none are agent-selectable"}
        return {
            "success": True,
            "harness": harness,
            "models": models,
            "total": len(discovered),
            "filtered": filtered_count,
            "latencyMs": int((time.monotonic() - started) * 1000),
            "baseUrl": resolved_base_url,
            "verifiedModel": verified_model,
            "modelCallable": bool(verified_model),
            "modelListed": bool(requested_model and requested_model in discovered),
            "search": search_query,
            "catalogSearched": catalog_searched,
            "catalogTotal": catalog_total,
            "contextWindows": context_windows,
        }
    except requests.RequestException as exc:
        return {"success": False, "error": f"Gateway /models request failed: {exc}"}
    except ValueError:
        return {"success": False, "error": "Gateway /models returned invalid JSON"}
