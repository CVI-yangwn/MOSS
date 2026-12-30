"""Multi-master MOSS cluster APIs."""

from __future__ import annotations

import asyncio
import shlex
import time
from urllib.parse import urlencode
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response

from ..auth import CurrentUser, current_user, fleet_signature_headers
from ..fleet import fleet_runtime, validate_base_url
from ..ownership import can_read_session, can_write_session
from ..services import cluster as cluster_svc
from ..services.agents.control import (
    create_agent_session,
    interrupt_agent_session,
    kill_agent_session,
    send_agent_message,
)
from ..services.agents.history import get_agent_history
from ..services.agents.discovery import get_agent_session, get_agent_status, list_agent_sessions

router = APIRouter()
_RESPONSE_HEADERS = {
    "content-type", "content-disposition", "content-range",
    "accept-ranges", "cache-control", "etag", "last-modified",
}
_CLUSTER_SESSIONS_CACHE_TTL = 8.0
_CLUSTER_SESSIONS_CACHE: dict[tuple[str, bool, str, str], tuple[float, dict]] = {}


def _clear_cluster_sessions_cache() -> None:
    _CLUSTER_SESSIONS_CACHE.clear()


def _join_script() -> str:
    peer_url = cluster_svc.local_node_record().get("base_url") or fleet_runtime.config.advertise_url
    return f"""#!/usr/bin/env bash
# join_moss.sh - join this node's local MOSS to {peer_url}
# Usage: curl -fsS {peer_url}/join_moss.sh | bash
set -euo pipefail

PEER_URL={shlex.quote(str(peer_url))}
TOKEN="${{MOSS_CLUSTER_SECRET:-}}"
PYTHON_BIN="${{APP_PYTHON:-}}"
if [[ -z "$PYTHON_BIN" ]]; then
  if command -v python3.10 >/dev/null 2>&1; then
    PYTHON_BIN=python3.10
  else
    PYTHON_BIN=python3
  fi
fi

moss_has_cluster_api() {{
  curl -fsS --max-time 2 "$1/api/cluster/status" >/dev/null 2>&1
}}

moss_is_reachable() {{
  curl -fsS --max-time 2 "$1/api/sessions?include_codex=false" >/dev/null 2>&1 \
    || curl -fsS --max-time 2 "$1/api/auth/me" >/dev/null 2>&1
}}

find_local_moss() {{
  local old_moss=""
  if [[ -n "${{MOSS_URL:-}}" ]]; then
    if moss_has_cluster_api "$MOSS_URL"; then
      echo "$MOSS_URL"
      return 0
    fi
    if moss_is_reachable "$MOSS_URL"; then
      old_moss="$MOSS_URL"
    fi
  fi
  if [[ -n "${{MOSS_PORT:-}}" ]]; then
    local url="http://127.0.0.1:${{MOSS_PORT}}"
    if moss_has_cluster_api "$url"; then
      echo "$url"
      return 0
    fi
    if [[ -z "$old_moss" ]] && moss_is_reachable "$url"; then
      old_moss="$url"
    fi
  fi
  for port in 8602 8601 8082 8080; do
    local url="http://127.0.0.1:${{port}}"
    if moss_has_cluster_api "$url"; then
      echo "$url"
      return 0
    fi
    if [[ -z "$old_moss" ]] && moss_is_reachable "$url"; then
      old_moss="$url"
    fi
  done
  if [[ -n "$old_moss" ]]; then
    echo "OLD:$old_moss"
    return 0
  fi
  return 1
}}

LOCAL_URL="$(find_local_moss || true)"
if [[ -z "$LOCAL_URL" ]]; then
  echo "[moss-join] local MOSS is not reachable. Start MOSS first, then re-run this command." >&2
  echo "[moss-join] example: MOSS_PORT=8601 bash scripts/restart_moss.sh" >&2
  exit 1
fi

if [[ "$LOCAL_URL" == OLD:* ]]; then
  LOCAL_URL="${{LOCAL_URL#OLD:}}"
  echo "[moss-join] local MOSS is reachable at $LOCAL_URL, but it does not expose /api/cluster/status." >&2
  echo "[moss-join] pull latest moss and restart this node, then re-run:" >&2
  echo "[moss-join]   git pull --ff-only" >&2
  echo "[moss-join]   bash scripts/restart_moss.sh" >&2
  exit 1
fi

echo "[moss-join] local: $LOCAL_URL"
echo "[moss-join] peer:  $PEER_URL"
payload="$("$PYTHON_BIN" - "$PEER_URL" "$TOKEN" <<'PY'
import json
import sys

print(json.dumps({{"url": sys.argv[1], "token": sys.argv[2]}}))
PY
)"
curl -fsS --max-time 20 -H 'content-type: application/json' --data-binary "$payload" "$LOCAL_URL/api/cluster/join-remote"
echo
"""


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _parse_global_session_id(value: str) -> tuple[str, str, str] | None:
    parts = value.split(":", 2)
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[1], parts[2]


def _with_node(session: dict) -> dict:
    item = dict(session)
    node_id = fleet_runtime.config.node_id
    node = cluster_svc.local_node_record()
    item["fleetNodeId"] = node_id
    item["fleetNodeName"] = node.get("name") or fleet_runtime.config.node_name
    item["fleetNodeUrl"] = node.get("base_url") or fleet_runtime.config.advertise_url
    item["fleetNodeIp"] = node.get("ip")
    item["nodeId"] = node_id
    local_id = item.get("localSessionId") or item.get("sessionId") or ""
    harness = item.get("harness") or item.get("kind") or item.get("agentType") or "claude"
    item["globalSessionId"] = f"{node_id}:{harness}:{local_id}"
    item["sessionAddress"] = f"{item['fleetNodeUrl']}#{harness}:{quote(str(local_id), safe='')}"
    return item


def _with_peer_node(session: dict, peer: dict) -> dict:
    item = dict(session)
    node_id = peer.get("node_id") or item.get("fleetNodeId") or item.get("nodeId") or ""
    base_url = peer.get("base_url") or item.get("fleetNodeUrl") or ""
    local_id = item.get("localSessionId") or item.get("sessionId") or ""
    harness = item.get("harness") or item.get("kind") or item.get("agentType") or "claude"
    item["fleetNodeId"] = node_id
    item["nodeId"] = node_id
    item["fleetNodeName"] = peer.get("name") or item.get("fleetNodeName") or node_id
    item["fleetNodeUrl"] = base_url
    item["fleetNodeIp"] = peer.get("ip") or item.get("fleetNodeIp")
    item["globalSessionId"] = item.get("globalSessionId") or f"{node_id}:{harness}:{local_id}"
    if base_url:
        item["sessionAddress"] = f"{base_url}#{harness}:{quote(str(local_id), safe='')}"
    return item


def _enrich_created_session(payload: dict, node: dict) -> dict:
    item = dict(payload)
    node_id = node.get("node_id") or fleet_runtime.config.node_id
    base_url = node.get("base_url") or fleet_runtime.config.advertise_url
    harness = item.get("harness") or item.get("kind") or item.get("agentType") or "claude"
    local_id = item.get("localSessionId") or item.get("sessionId") or item.get("name") or ""
    item.setdefault("fleetNodeId", node_id)
    item.setdefault("nodeId", node_id)
    item.setdefault("fleetNodeName", node.get("name") or node_id)
    item.setdefault("fleetNodeUrl", base_url)
    item.setdefault("fleetNodeIp", node.get("ip"))
    if local_id:
        item.setdefault("localSessionId", local_id)
        item.setdefault("globalSessionId", f"{node_id}:{harness}:{local_id}")
        if base_url:
            item.setdefault("sessionAddress", f"{base_url}#{harness}:{quote(str(local_id), safe='')}")
    return item


def _matches_created_session(session: dict, payload: dict) -> bool:
    name = str(payload.get("name") or "")
    cwd = str(payload.get("workDir") or payload.get("cwd") or "")
    if name:
        tmux_values = [
            str(session.get("tmuxSession") or ""),
            str(session.get("inTmux") or ""),
            str(session.get("tmuxName") or ""),
            str(session.get("name") or ""),
        ]
        if any(value == name or value.startswith(f"{name}:") for value in tmux_values):
            return True
    return bool(cwd and session.get("cwd") == cwd and session.get("alive"))


async def _resolve_local_created_session(payload: dict, user: CurrentUser, harness: str) -> dict | None:
    for _ in range(12):
        items = await asyncio.to_thread(list_agent_sessions, user, True, harness)
        match = next((item for item in items if _matches_created_session(item, payload)), None)
        if match:
            return _with_node(match)
        await asyncio.sleep(1)
    return None


async def _resolve_peer_created_session(payload: dict, peer: dict, user: CurrentUser, harness: str) -> dict | None:
    query = urlencode({"include_dead": "true", "harness": harness})
    for _ in range(12):
        try:
            resp = await _request_peer(peer, "GET", "/worker/v1/sessions", user, query=query, timeout_seconds=10)
            if resp.status_code < 400:
                items = resp.json()
                if isinstance(items, list):
                    match = next((item for item in items if _matches_created_session(item, payload)), None)
                    if match:
                        return _with_peer_node(match, peer)
        except Exception:
            pass
        await asyncio.sleep(1)
    return None


def _cluster_token_ok(token: str) -> bool:
    secret = fleet_runtime.config.cluster_secret
    return not secret or token == secret


async def _request_peer(
    peer: dict,
    method: str,
    path: str,
    user: CurrentUser,
    *,
    query: str = "",
    body: bytes = b"",
    request: Request | None = None,
    timeout_seconds: float | None = None,
) -> httpx.Response:
    url = peer["base_url"].rstrip("/") + path
    if query:
        url += "?" + query
    headers = fleet_signature_headers(user, method, path)
    if request:
        for key in ("content-type", "accept", "range", "if-none-match", "if-modified-since"):
            value = request.headers.get(key)
            if value:
                headers[key] = value
    timeout = httpx.Timeout(timeout_seconds or fleet_runtime.config.request_timeout_seconds)
    async with httpx.AsyncClient(timeout=timeout, verify=False, follow_redirects=False, trust_env=False) as client:
        return await client.request(method, url, content=body, headers=headers)


@router.get("/api/cluster/status")
async def cluster_status():
    return JSONResponse({
        "node": cluster_svc.local_node_record(),
        "peers": cluster_svc.list_peers(include_self=False),
        "nodes": cluster_svc.list_peers(include_self=True),
    })


@router.get("/join_moss.sh")
async def join_moss_script():
    return Response(_join_script(), media_type="text/x-shellscript")


@router.post("/api/cluster/peers")
async def add_peer(request: Request):
    body = await _json_body(request)
    try:
        peer = await asyncio.to_thread(cluster_svc.upsert_peer, body)
    except ValueError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"success": True, "peer": peer})


@router.delete("/api/cluster/peers/{node_id}")
async def delete_peer(node_id: str):
    removed = await asyncio.to_thread(cluster_svc.remove_peer, node_id)
    return JSONResponse({"success": removed})


@router.patch("/api/cluster/nodes/{node_id}")
async def rename_node(node_id: str, request: Request):
    body = await _json_body(request)
    try:
        node = await asyncio.to_thread(cluster_svc.set_node_name, node_id, str(body.get("name") or ""))
    except ValueError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"success": True, "node": node, "nodes": cluster_svc.list_peers(include_self=True)})


@router.post("/api/cluster/join")
async def accept_join(request: Request):
    body = await _json_body(request)
    if not _cluster_token_ok(str(body.get("token") or "")):
        return JSONResponse({"success": False, "error": "invalid cluster token"}, status_code=403)
    try:
        peer = await asyncio.to_thread(cluster_svc.upsert_peer, body.get("node") or body)
    except ValueError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    return JSONResponse({
        "success": True,
        "node": cluster_svc.local_node_record(),
        "peer": peer,
        "peers": cluster_svc.list_peers(include_self=True),
    })


@router.post("/api/cluster/join-remote")
async def join_remote(request: Request):
    body = await _json_body(request)
    remote_url = validate_base_url(str(body.get("url") or body.get("remoteUrl") or ""))
    token = str(body.get("token") or "")
    payload = {"token": token, "node": cluster_svc.local_node_record()}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10), verify=False, trust_env=False) as client:
            resp = await client.post(f"{remote_url}/api/cluster/join", json=payload)
    except Exception as exc:
        return JSONResponse({"success": False, "error": str(exc), "remoteUrl": remote_url}, status_code=502)
    try:
        data = resp.json()
    except Exception:
        data = {"error": resp.text}
    if resp.status_code >= 400 or not data.get("success"):
        return JSONResponse({"success": False, "remoteUrl": remote_url, **data}, status_code=resp.status_code)
    imported = await asyncio.to_thread(cluster_svc.import_peers, data.get("peers") or [data.get("node") or {}])
    propagated = []
    propagation_errors = []
    known_peers = [
        peer for peer in cluster_svc.list_peers(include_self=False)
        if peer.get("base_url") and peer.get("base_url").rstrip("/") != remote_url.rstrip("/")
    ]
    if known_peers:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10), verify=False, trust_env=False) as client:
            for peer in known_peers:
                try:
                    peer_resp = await client.post(f"{peer['base_url'].rstrip('/')}/api/cluster/join", json=payload)
                    peer_data = peer_resp.json()
                    if peer_resp.status_code >= 400 or not peer_data.get("success"):
                        propagation_errors.append({
                            "node_id": peer.get("node_id"),
                            "base_url": peer.get("base_url"),
                            "error": peer_data.get("error") or peer_resp.text,
                        })
                        continue
                    propagated.append(peer.get("node_id"))
                except Exception as exc:
                    propagation_errors.append({
                        "node_id": peer.get("node_id"),
                        "base_url": peer.get("base_url"),
                        "error": str(exc),
                    })
    return JSONResponse({
        "success": True,
        "remoteUrl": remote_url,
        "joined": data.get("node"),
        "imported": imported,
        "propagated": propagated,
        "propagationErrors": propagation_errors,
        "nodes": cluster_svc.list_peers(include_self=True),
    })


@router.get("/api/cluster/sessions")
async def cluster_sessions(
    request: Request,
    include_dead: bool = Query(default=False),
    harness: str = Query(default=""),
    node_id: str = Query(default=""),
):
    user = current_user(request)
    target_node_id = node_id.strip()
    cache_key = (user.user_id, bool(include_dead), harness.strip(), target_node_id or "all")
    cached = _CLUSTER_SESSIONS_CACHE.get(cache_key)
    now = time.monotonic()
    if cached and now - cached[0] < _CLUSTER_SESSIONS_CACHE_TTL:
        return JSONResponse(cached[1])
    include_local = not target_node_id or target_node_id in {"all", "local", fleet_runtime.config.node_id}
    sessions = []
    if include_local:
        local_items = await asyncio.to_thread(list_agent_sessions, user, include_dead, harness.strip() or None)
        sessions = [_with_node(item) for item in local_items]
    errors = []
    query = urlencode({"include_dead": str(include_dead).lower(), "harness": harness})

    async def fetch(peer: dict):
        try:
            resp = await _request_peer(peer, "GET", "/worker/v1/sessions", user, query=query)
            resp.raise_for_status()
            items = resp.json()
            if not isinstance(items, list):
                raise ValueError("peer returned a non-list session response")
            return peer, items, None
        except Exception as exc:
            return peer, [], str(exc)

    peers = cluster_svc.list_peers(include_self=False)
    if target_node_id in {"local", fleet_runtime.config.node_id}:
        peers = []
    elif target_node_id and target_node_id != "all":
        peers = [peer for peer in peers if peer.get("node_id") == target_node_id]
        if not peers:
            payload = {
                "sessions": sessions,
                "errors": [{"node_id": target_node_id, "error": "Cluster peer not found"}],
                "nodes": cluster_svc.list_peers(include_self=True),
            }
            _CLUSTER_SESSIONS_CACHE[cache_key] = (time.monotonic(), payload)
            return JSONResponse(payload)
    results = await asyncio.gather(*(fetch(peer) for peer in peers))
    for peer, items, error in results:
        if error:
            errors.append({"node_id": peer["node_id"], "node_name": peer.get("name"), "error": error})
        else:
            sessions.extend(_with_peer_node(item, peer) for item in items)
    payload = {"sessions": sessions, "errors": errors, "nodes": cluster_svc.list_peers(include_self=True)}
    _CLUSTER_SESSIONS_CACHE[cache_key] = (time.monotonic(), payload)
    if len(_CLUSTER_SESSIONS_CACHE) > 128:
        oldest = min(_CLUSTER_SESSIONS_CACHE, key=lambda key: _CLUSTER_SESSIONS_CACHE[key][0])
        _CLUSTER_SESSIONS_CACHE.pop(oldest, None)
    return JSONResponse(payload)


@router.post("/api/cluster/sessions")
async def create_cluster_session(request: Request):
    user = current_user(request)
    body = await _json_body(request)
    harness = str(body.get("harness") or body.get("agentType") or "claude")
    target_node_id = str(body.get("nodeId") or body.get("fleetNodeId") or body.get("node_id") or "").strip()
    if target_node_id in {"", "local", fleet_runtime.config.node_id}:
        result = await asyncio.to_thread(
            create_agent_session,
            user,
            str(body.get("name") or "").strip() or None,
            str(body.get("workDir", body.get("cwd", ""))).strip(),
            body.get("resumeSessionId"),
            bool(body.get("dangerousMode", False)),
            harness,
            body.get("prompt") or None,
            None,
            None,
            bool(body.get("headless", False)),
            str(request.base_url).rstrip("/"),
            str(body.get("model") or "").strip() or None,
        )
        if result.get("success"):
            _clear_cluster_sessions_cache()
            resolved = await _resolve_local_created_session(result, user, harness)
            result = resolved or _enrich_created_session(result, cluster_svc.local_node_record())
            result["success"] = True
            if not resolved:
                result["pendingRegistration"] = True
        return JSONResponse(result, status_code=200 if result.get("success") else 400)

    peer = cluster_svc.get_peer(target_node_id)
    if not peer:
        return JSONResponse({"success": False, "error": "Cluster peer not found", "node_id": target_node_id}, status_code=404)
    try:
        resp = await _request_peer(
            peer,
            "POST",
            "/worker/v1/sessions",
            user,
            body=await request.body(),
            request=request,
            timeout_seconds=90,
        )
    except httpx.TimeoutException:
        return JSONResponse({"success": False, "error": "Cluster peer request timed out", "node_id": target_node_id}, status_code=504)
    except httpx.HTTPError as exc:
        return JSONResponse({"success": False, "error": str(exc), "node_id": target_node_id}, status_code=502)
    try:
        payload = resp.json()
    except Exception:
        payload = {"success": False, "error": resp.text}
    if isinstance(payload, dict) and payload.get("success"):
        _clear_cluster_sessions_cache()
        resolved = await _resolve_peer_created_session(payload, peer, user, harness)
        payload = resolved or _enrich_created_session(payload, peer)
        payload["success"] = True
        if not resolved:
            payload["pendingRegistration"] = True
    return JSONResponse(payload, status_code=resp.status_code)


async def _route_local(local_session_id: str, harness: str, request: Request, method: str, suffix: str) -> Response:
    user = current_user(request)
    meta = await asyncio.to_thread(get_agent_session, local_session_id, harness or None)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)
    effective_harness = meta.get("harness") or harness or None

    if method == "GET" and suffix == "/history":
        if not can_read_session(meta, user):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        limit = int(request.query_params.get("limit") or 200)
        offset = int(request.query_params.get("offset") or 0)
        result = await asyncio.to_thread(get_agent_history, local_session_id, max(0, limit), max(0, offset), effective_harness)
        return JSONResponse(result, status_code=200 if result.get("success") else 404)

    if method == "GET" and suffix == "/status":
        if not can_read_session(meta, user):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        result = await asyncio.to_thread(get_agent_status, local_session_id, effective_harness)
        return JSONResponse(result, status_code=200 if result.get("success") else 404)

    if method == "POST" and suffix == "/send":
        if not can_write_session(meta, user):
            return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
        body = await _json_body(request)
        result = await asyncio.to_thread(send_agent_message, local_session_id, body.get("message") or body.get("text") or "", effective_harness)
        return JSONResponse(result, status_code=200 if result.get("success") else 400)

    if method == "POST" and suffix == "/interrupt":
        if not can_write_session(meta, user):
            return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
        result = await asyncio.to_thread(interrupt_agent_session, local_session_id, effective_harness)
        return JSONResponse(result, status_code=200 if result.get("success") else 400)

    if method == "DELETE" and suffix == "":
        if not can_write_session(meta, user):
            return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
        result = await asyncio.to_thread(kill_agent_session, local_session_id, user, effective_harness)
        if result.get("success"):
            _clear_cluster_sessions_cache()
        return JSONResponse(result, status_code=200 if result.get("success") else 400)

    return JSONResponse({"error": "Unsupported cluster route"}, status_code=404)


async def _route_global(global_session_id: str, request: Request, method: str, suffix: str) -> Response:
    parsed = _parse_global_session_id(global_session_id)
    if not parsed:
        return JSONResponse({"error": "global_session_id must be node_id:harness:session_id"}, status_code=400)
    node_id, harness, local_session_id = parsed
    if node_id in {"local", fleet_runtime.config.node_id}:
        return await _route_local(local_session_id, harness, request, method, suffix)
    peer = cluster_svc.get_peer(node_id)
    if not peer:
        return JSONResponse({"error": "Cluster peer not found", "node_id": node_id}, status_code=404)
    query = request.url.query
    joiner = "&" if query else ""
    query = f"{query}{joiner}{urlencode({'harness': harness})}"
    try:
        resp = await _request_peer(
            peer,
            method,
            f"/worker/v1/sessions/{local_session_id}{suffix}",
            current_user(request),
            query=query,
            body=await request.body(),
            request=request,
        )
    except httpx.TimeoutException:
        return JSONResponse({"error": "Cluster peer request timed out", "node_id": node_id}, status_code=504)
    except httpx.HTTPError as exc:
        return JSONResponse({"error": str(exc), "node_id": node_id}, status_code=502)
    headers = {key: value for key, value in resp.headers.items() if key.lower() in _RESPONSE_HEADERS}
    if method in {"POST", "DELETE"} and resp.status_code < 400:
        _clear_cluster_sessions_cache()
    return Response(content=resp.content, status_code=resp.status_code, headers=headers)


@router.get("/api/cluster/sessions/{global_session_id}/history")
async def cluster_history(global_session_id: str, request: Request):
    return await _route_global(global_session_id, request, "GET", "/history")


@router.get("/api/cluster/sessions/{global_session_id}/status")
async def cluster_session_status(global_session_id: str, request: Request):
    return await _route_global(global_session_id, request, "GET", "/status")


@router.post("/api/cluster/sessions/{global_session_id}/send")
async def cluster_send(global_session_id: str, request: Request):
    return await _route_global(global_session_id, request, "POST", "/send")


@router.post("/api/cluster/sessions/{global_session_id}/interrupt")
async def cluster_interrupt(global_session_id: str, request: Request):
    return await _route_global(global_session_id, request, "POST", "/interrupt")


@router.delete("/api/cluster/sessions/{global_session_id}")
async def cluster_delete_session(global_session_id: str, request: Request):
    return await _route_global(global_session_id, request, "DELETE", "")


@router.get("/api/cluster/nodes/{node_id}/tmux/sessions/{name}/capture")
async def cluster_tmux_capture(node_id: str, name: str, request: Request, lines: int = Query(default=80, ge=1, le=300)):
    if node_id in {"local", fleet_runtime.config.node_id}:
        from ..ownership import owns_tmux
        from ..sessions.tmux_sessions import capture_tmux_session

        if not owns_tmux(name, current_user(request)):
            return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
        result = await asyncio.to_thread(capture_tmux_session, name, lines)
        return JSONResponse(result, status_code=200 if result.get("success") else 400)
    peer = cluster_svc.get_peer(node_id)
    if not peer:
        return JSONResponse({"success": False, "error": "Cluster peer not found", "node_id": node_id}, status_code=404)
    try:
        resp = await _request_peer(
            peer,
            "GET",
            f"/worker/v1/tmux/sessions/{quote(name, safe='')}/capture",
            current_user(request),
            query=request.url.query,
            request=request,
        )
    except httpx.TimeoutException:
        return JSONResponse({"success": False, "error": "Cluster peer request timed out", "node_id": node_id}, status_code=504)
    except httpx.HTTPError as exc:
        return JSONResponse({"success": False, "error": str(exc), "node_id": node_id}, status_code=502)
    headers = {key: value for key, value in resp.headers.items() if key.lower() in _RESPONSE_HEADERS}
    return Response(content=resp.content, status_code=resp.status_code, headers=headers)
