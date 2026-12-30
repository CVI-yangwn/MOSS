"""Controller APIs for managing agent sessions across MOSS nodes."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from urllib.parse import urlencode, urlparse, urlunparse

import httpx
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response

from ..auth import COOKIE_NAME, CurrentUser, current_user, fleet_signature_headers, parse_cookie
from ..event_bus import event_bus
from ..fleet import fleet_runtime
from ..ownership import can_read_session, can_write_session
from ..services.agents.history import get_agent_history
from ..services.agents.discovery import get_agent_session, get_agent_status
from ..services.agents.control import (
    interrupt_agent_session,
    kill_agent_session,
    send_agent_message,
)


router = APIRouter()
_RESPONSE_HEADERS = {
    "content-type", "content-disposition", "content-range",
    "accept-ranges", "cache-control", "etag", "last-modified",
}


def _upstream_headers(user: CurrentUser, method: str, path: str, request: Request | None = None) -> dict[str, str]:
    headers = fleet_signature_headers(user, method, path)
    if request:
        for key in ("content-type", "accept", "range", "if-none-match", "if-modified-since"):
            value = request.headers.get(key)
            if value:
                headers[key] = value
    return headers


async def _request_node(
    node: dict,
    method: str,
    path: str,
    user: CurrentUser,
    *,
    query: str = "",
    body: bytes = b"",
    request: Request | None = None,
) -> httpx.Response:
    url = node["base_url"].rstrip("/") + path
    if query:
        url += "?" + query
    timeout = httpx.Timeout(fleet_runtime.config.request_timeout_seconds)
    async with httpx.AsyncClient(
        timeout=timeout, verify=False, follow_redirects=False, trust_env=False
    ) as client:
        return await client.request(
            method,
            url,
            content=body,
            headers=_upstream_headers(user, method, path, request),
        )


async def _online_node(node_id: str) -> tuple[dict | None, JSONResponse | None]:
    node = await fleet_runtime.get_node(node_id)
    if not node:
        return None, JSONResponse({"error": "Fleet node not found"}, status_code=404)
    if node.get("status") != "online":
        return None, JSONResponse({"error": "Fleet node is offline", "node": node}, status_code=503)
    return node, None


def _parse_global_session_id(value: str) -> tuple[str, str, str] | None:
    parts = value.split(":", 2)
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[1], parts[2]


def _enrich_event(event: dict, node: dict | None = None) -> dict:
    item = dict(event)
    if node:
        item["fleetNodeId"] = node["node_id"]
        item["fleetNodeName"] = node.get("name") or node["node_id"]
    else:
        item.setdefault("fleetNodeId", fleet_runtime.config.node_id)
        item.setdefault("fleetNodeName", fleet_runtime.config.node_name)
    local_id = item.get("localSessionId") or item.get("sessionId") or ""
    harness = item.get("harness") or item.get("kind") or item.get("agentType") or "claude"
    if local_id and not item.get("globalSessionId"):
        item["globalSessionId"] = f"{item['fleetNodeId']}:{harness}:{local_id}"
    return item


def _node_events_ws_url(node: dict, user: CurrentUser, since: float = 0.0) -> str:
    parsed = urlparse(node["base_url"])
    scheme = "wss" if parsed.scheme == "https" else "ws"
    query = urlencode({"user": user.username, "since": str(since)})
    return urlunparse((scheme, parsed.netloc, "/worker/v1/events/ws", "", query, ""))


async def _aggregate(path: str, user: CurrentUser, result_key: str, *, query: str = "") -> dict:
    nodes = await fleet_runtime.list_nodes()
    online = [node for node in nodes if node.get("status") == "online"]

    async def fetch(node: dict):
        try:
            response = await _request_node(node, "GET", path, user, query=query)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, list):
                raise ValueError("node returned a non-list response")
            enriched = []
            for item in data:
                item = dict(item)
                item["fleetNodeId"] = node["node_id"]
                item["fleetNodeName"] = node.get("name") or node["node_id"]
                local_id = item.get("localSessionId") or item.get("sessionId") or ""
                harness = item.get("harness") or item.get("kind") or "claude"
                item["globalSessionId"] = f"{node['node_id']}:{harness}:{local_id}"
                enriched.append(item)
            return node, enriched, None
        except Exception as exc:
            return node, [], str(exc)

    results = await asyncio.gather(*(fetch(node) for node in online))
    items = []
    errors = []
    for node, node_items, error in results:
        items.extend(node_items)
        if error:
            errors.append({"node_id": node["node_id"], "node_name": node.get("name"), "error": error})
    for node in nodes:
        if node.get("status") != "online":
            errors.append({"node_id": node["node_id"], "node_name": node.get("name"), "error": "offline"})
    return {result_key: items, "errors": errors, "nodes": nodes}


async def _aggregate_events(user: CurrentUser, *, since: float = 0.0, limit: int = 200) -> dict:
    if not fleet_runtime.is_controller:
        items = await event_bus.recent(since=since, limit=limit)
        return {"events": [_enrich_event(item) for item in items], "errors": [], "nodes": [fleet_runtime.local_record()]}

    nodes = await fleet_runtime.list_nodes()
    online = [node for node in nodes if node.get("status") == "online"]

    async def fetch(node: dict):
        try:
            query = urlencode({"since": str(since), "limit": str(limit)})
            response = await _request_node(node, "GET", "/worker/v1/events", user, query=query)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, list):
                raise ValueError("node returned a non-list event response")
            return node, [_enrich_event(item, node) for item in data], None
        except Exception as exc:
            return node, [], str(exc)

    results = await asyncio.gather(*(fetch(node) for node in online))
    events = []
    errors = []
    for node, node_events, error in results:
        events.extend(node_events)
        if error:
            errors.append({"node_id": node["node_id"], "node_name": node.get("name"), "error": error})
    for node in nodes:
        if node.get("status") != "online":
            errors.append({"node_id": node["node_id"], "node_name": node.get("name"), "error": "offline"})
    events.sort(key=lambda item: float(item.get("timestamp") or 0.0))
    return {"events": events[-max(0, limit):], "errors": errors, "nodes": nodes}


def _node_supports_harness(node: dict, harness: str) -> bool:
    harnesses = node.get("harnesses") or {}
    return not harness or harness in harnesses or not harnesses


async def _select_node(harness: str = "", requested_node: str = "") -> tuple[dict | None, JSONResponse | None]:
    if requested_node:
        return await _online_node(requested_node)
    nodes = [node for node in await fleet_runtime.list_nodes() if node.get("status") == "online"]
    nodes = [node for node in nodes if _node_supports_harness(node, harness)]
    if not nodes:
        return None, JSONResponse({"error": "No online fleet node supports the requested harness"}, status_code=503)
    nodes.sort(key=lambda node: (
        float((node.get("metrics") or {}).get("load1") or 0),
        node.get("name") or node["node_id"],
    ))
    return nodes[0], None


@router.get("/api/fleet/status")
async def fleet_status():
    status = fleet_runtime.status()
    status["nodes"] = await fleet_runtime.list_nodes()
    return JSONResponse(status)


@router.get("/api/fleet/nodes")
async def fleet_nodes():
    return JSONResponse(await fleet_runtime.list_nodes())


@router.get("/api/fleet/sessions")
async def fleet_sessions(request: Request, include_dead: bool = False, harness: str = ""):
    if not fleet_runtime.is_controller:
        return JSONResponse({"error": "Fleet aggregation is only available on the controller"}, status_code=403)
    query = urlencode({"include_dead": str(include_dead).lower(), "harness": harness})
    return JSONResponse(await _aggregate("/worker/v1/sessions", current_user(request), "sessions", query=query))


@router.get("/api/fleet/events")
async def fleet_events(request: Request, since: float = 0, limit: int = 200):
    return JSONResponse(await _aggregate_events(current_user(request), since=since, limit=limit))


@router.post("/api/fleet/sessions")
async def create_fleet_session(request: Request):
    if not fleet_runtime.is_controller:
        return JSONResponse({"error": "Fleet scheduling is only available on the controller"}, status_code=403)
    body = await request.body()
    try:
        data = await request.json()
    except Exception:
        data = {}
    harness = str(data.get("harness") or data.get("agentType") or "claude")
    requested_node = str(data.get("nodeId") or data.get("fleetNodeId") or "")
    node, error = await _select_node(harness, requested_node)
    if error:
        return error
    try:
        response = await _request_node(node, "POST", "/worker/v1/sessions", current_user(request), body=body, request=request)
    except httpx.TimeoutException:
        return JSONResponse({"error": "Fleet node request timed out", "node_id": node["node_id"]}, status_code=504)
    except httpx.HTTPError as exc:
        return JSONResponse({"error": str(exc), "node_id": node["node_id"]}, status_code=502)
    payload = response.json()
    if isinstance(payload, dict):
        payload.setdefault("fleetNodeId", node["node_id"])
        payload.setdefault("fleetNodeName", node.get("name") or node["node_id"])
    return JSONResponse(payload, status_code=response.status_code)


async def _route_global_session(global_session_id: str, request: Request, method: str, suffix: str) -> Response:
    parsed = _parse_global_session_id(global_session_id)
    if not parsed:
        return JSONResponse({"error": "global_session_id must be node_id:harness:local_session_id"}, status_code=400)
    node_id, harness, local_session_id = parsed
    if node_id in {"local", fleet_runtime.config.node_id}:
        return await _route_local_session(local_session_id, harness, request, method, suffix)
    node, error = await _online_node(node_id)
    if error:
        return error
    query = request.url.query
    joiner = "&" if query else ""
    query = f"{query}{joiner}{urlencode({'harness': harness})}"
    try:
        response = await _request_node(
            node,
            method,
            f"/worker/v1/sessions/{local_session_id}{suffix}",
            current_user(request),
            query=query,
            body=await request.body(),
            request=request,
        )
    except httpx.TimeoutException:
        return JSONResponse({"error": "Fleet node request timed out", "node_id": node_id}, status_code=504)
    except httpx.HTTPError as exc:
        return JSONResponse({"error": str(exc), "node_id": node_id}, status_code=502)
    headers = {key: value for key, value in response.headers.items() if key.lower() in _RESPONSE_HEADERS}
    return Response(content=response.content, status_code=response.status_code, headers=headers)


async def _route_local_session(local_session_id: str, harness: str, request: Request, method: str, suffix: str) -> Response:
    user = current_user(request)
    meta = await asyncio.to_thread(get_agent_session, local_session_id, harness or None)
    if not meta:
        return JSONResponse({"success": False, "error": "Session not found"}, status_code=404)

    if method == "GET" and suffix == "/history":
        if not can_read_session(meta, user):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        limit = int(request.query_params.get("limit") or 200)
        offset = int(request.query_params.get("offset") or 0)
        result = await asyncio.to_thread(get_agent_history, local_session_id, max(0, limit), max(0, offset), meta.get("harness") or harness or None)
        return JSONResponse(result, status_code=200 if result.get("success") else 404)

    if method == "GET" and suffix == "/status":
        if not can_read_session(meta, user):
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        result = await asyncio.to_thread(get_agent_status, local_session_id, meta.get("harness") or harness or None)
        return JSONResponse(result, status_code=200 if result.get("success") else 404)

    if method == "POST" and suffix == "/send":
        if not can_write_session(meta, user):
            return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
        try:
            body = await request.json()
        except Exception:
            body = {}
        message = body.get("message") or body.get("text") or ""
        result = await asyncio.to_thread(send_agent_message, local_session_id, message, meta.get("harness") or harness or None)
        return JSONResponse(result, status_code=200 if result.get("success") else 400)

    if method == "POST" and suffix == "/interrupt":
        if not can_write_session(meta, user):
            return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
        result = await asyncio.to_thread(interrupt_agent_session, local_session_id, meta.get("harness") or harness or None)
        return JSONResponse(result, status_code=200 if result.get("success") else 400)

    if method == "DELETE" and suffix == "":
        result = await asyncio.to_thread(kill_agent_session, local_session_id, user, meta.get("harness") or harness or None)
        return JSONResponse(result, status_code=200 if result.get("success") else 400)

    return JSONResponse({"error": "Unsupported local fleet route"}, status_code=404)


@router.get("/api/fleet/sessions/{global_session_id}/history")
async def fleet_history(global_session_id: str, request: Request):
    return await _route_global_session(global_session_id, request, "GET", "/history")


@router.post("/api/fleet/sessions/{global_session_id}/send")
async def fleet_send(global_session_id: str, request: Request):
    return await _route_global_session(global_session_id, request, "POST", "/send")


@router.post("/api/fleet/sessions/{global_session_id}/interrupt")
async def fleet_interrupt(global_session_id: str, request: Request):
    return await _route_global_session(global_session_id, request, "POST", "/interrupt")


@router.delete("/api/fleet/sessions/{global_session_id}")
async def fleet_delete(global_session_id: str, request: Request):
    return await _route_global_session(global_session_id, request, "DELETE", "")


@router.api_route(
    "/api/fleet/nodes/{node_id}/proxy/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    # A transparent catch-all proxy cannot be described usefully in OpenAPI, and
    # FastAPI derives its operation id from name+path only (not the method), so
    # a multi-method api_route logged "Duplicate Operation ID" on every
    # /openapi.json build. Keep it out of the schema instead.
    include_in_schema=False,
)
async def fleet_proxy(node_id: str, path: str, request: Request):
    if not fleet_runtime.is_controller:
        return JSONResponse({"error": "Fleet proxying is only available on the controller"}, status_code=403)
    if path.startswith("api/fleet"):
        return JSONResponse({"error": "Nested fleet proxying is not allowed"}, status_code=400)
    node, error = await _online_node(node_id)
    if error:
        return error
    upstream_path = "/" + path.lstrip("/")
    try:
        response = await _request_node(
            node,
            request.method,
            upstream_path,
            current_user(request),
            query=request.url.query,
            body=await request.body(),
            request=request,
        )
    except httpx.TimeoutException:
        return JSONResponse({"error": "Fleet node request timed out", "node_id": node_id}, status_code=504)
    except httpx.HTTPError as exc:
        return JSONResponse({"error": str(exc), "node_id": node_id}, status_code=502)
    headers = {key: value for key, value in response.headers.items() if key.lower() in _RESPONSE_HEADERS}
    return Response(content=response.content, status_code=response.status_code, headers=headers)


def _ws_user(websocket: WebSocket) -> CurrentUser:
    user = parse_cookie(websocket.cookies.get(COOKIE_NAME))
    if user:
        return user
    username = websocket.query_params.get("user", "").strip()
    if username:
        return CurrentUser(user_id=f"user:{username.lower()}", username=username, authenticated=True)
    return CurrentUser(user_id="user:shared", username="shared", authenticated=False)


async def _send_json_safe(websocket: WebSocket, payload: dict, send_lock: asyncio.Lock | None = None) -> None:
    with suppress(Exception):
        if send_lock is None:
            await websocket.send_json(payload)
        else:
            async with send_lock:
                await websocket.send_json(payload)


async def _stream_local_events(websocket: WebSocket, queue: asyncio.Queue, send_lock: asyncio.Lock) -> None:
    while True:
        event = await queue.get()
        async with send_lock:
            await websocket.send_json(_enrich_event(event))


async def _stream_node_events(websocket: WebSocket, node: dict, user: CurrentUser, since: float, send_lock: asyncio.Lock) -> None:
    import websockets

    upstream_url = _node_events_ws_url(node, user, since)
    async with websockets.connect(upstream_url, max_size=16 * 1024 * 1024) as upstream:
        async for message in upstream:
            if isinstance(message, bytes):
                continue
            try:
                payload = json.loads(message)
            except json.JSONDecodeError:
                continue
            if payload.get("type") == "hello":
                async with send_lock:
                    await websocket.send_json({
                        "type": "node.hello",
                        "fleetNodeId": node["node_id"],
                        "fleetNodeName": node.get("name") or node["node_id"],
                        "node": payload.get("node") or node,
                    })
                continue
            async with send_lock:
                await websocket.send_json(_enrich_event(payload, node))


async def _stream_node_events_forever(
    websocket: WebSocket,
    node: dict,
    user: CurrentUser,
    since: float,
    send_lock: asyncio.Lock,
) -> None:
    cursor = since
    while True:
        try:
            await _stream_node_events(websocket, node, user, cursor, send_lock)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await _send_json_safe(websocket, {
                "type": "node.error",
                "fleetNodeId": node["node_id"],
                "fleetNodeName": node.get("name") or node["node_id"],
                "message": str(exc),
            }, send_lock)
            cursor = time.time()
            await asyncio.sleep(5)


@router.websocket("/ws/fleet/events")
async def fleet_events_ws(websocket: WebSocket):
    user = _ws_user(websocket)
    replay_since = float(websocket.query_params.get("since", "0") or 0)
    await websocket.accept()
    send_lock = asyncio.Lock()
    await _send_json_safe(websocket, {
        "type": "hello",
        "mode": fleet_runtime.config.mode,
        "node": fleet_runtime.local_record(),
    }, send_lock)

    tasks: list[asyncio.Task] = []
    local_queue = None
    try:
        if fleet_runtime.is_controller:
            nodes = [node for node in await fleet_runtime.list_nodes() if node.get("status") == "online"]
            await _send_json_safe(websocket, {"type": "fleet.ready", "nodes": nodes}, send_lock)
            tasks = [
                asyncio.create_task(_stream_node_events_forever(websocket, node, user, replay_since, send_lock))
                for node in nodes
            ]
        else:
            local_queue = await event_bus.subscribe(replay_since=replay_since)
            tasks = [asyncio.create_task(_stream_local_events(websocket, local_queue, send_lock))]

        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break
            if message.get("text"):
                with suppress(json.JSONDecodeError):
                    payload = json.loads(message["text"])
                    if payload.get("type") == "ping":
                        await _send_json_safe(websocket, {"type": "pong", "timestamp": time.time()}, send_lock)
    except WebSocketDisconnect:
        pass
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if local_queue is not None:
            await event_bus.unsubscribe(local_queue)


@router.websocket("/ws/fleet/{node_id}/{path:path}")
async def fleet_websocket(node_id: str, path: str, websocket: WebSocket):
    await websocket.accept()
    if not fleet_runtime.is_controller:
        await websocket.send_json({"type": "error", "message": "Fleet proxying is only available on the controller"})
        await websocket.close(code=1008)
        return
    node = await fleet_runtime.get_node(node_id)
    if not node or node.get("status") != "online":
        await websocket.send_json({"type": "error", "message": "Fleet node is offline or unknown"})
        await websocket.close(code=1013)
        return
    if path.startswith("ws/fleet"):
        await websocket.close(code=1008)
        return

    parsed = urlparse(node["base_url"])
    scheme = "wss" if parsed.scheme == "https" else "ws"
    user = _ws_user(websocket)
    query = urlencode({"user": user.username})
    upstream_url = urlunparse((scheme, parsed.netloc, "/" + path.lstrip("/"), "", query, ""))

    try:
        import websockets

        async with websockets.connect(upstream_url, max_size=16 * 1024 * 1024) as upstream:
            async def client_to_upstream():
                while True:
                    message = await websocket.receive()
                    if message.get("type") == "websocket.disconnect":
                        break
                    if message.get("text") is not None:
                        await upstream.send(message["text"])
                    elif message.get("bytes") is not None:
                        await upstream.send(message["bytes"])

            async def upstream_to_client():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            tasks = [asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client())]
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                task.result()
    except Exception as exc:
        try:
            await websocket.send_json({"type": "error", "message": f"Fleet websocket proxy failed: {exc}"})
        finally:
            await websocket.close(code=1011)
