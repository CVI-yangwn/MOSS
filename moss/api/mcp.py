"""Owner-scoped MCP connection details.

Backs the "connect MCP" panel: the streamable HTTP endpoint, this owner's bearer
token, ready-to-paste client configs, and the tool catalog. Everything is scoped
to the caller, so the token you are shown only ever acts as you.
"""

from __future__ import annotations

import os
import socket

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import mcp_auth
from ..auth import current_user
from ..mcp_auth import MCP_PATH


router = APIRouter()

# Tools that only read. Everything else can change session state, which the
# panel surfaces so nobody hands a write token to something unsupervised.
# This is also the enforcement whitelist for scope="readonly" tokens - see
# mcp_server._require_write_scope(), called by every tool NOT in this set.
READ_ONLY_TOOLS = {
    "moss_open_ui",
    "moss_harnesses",
    "moss_whoami",
    "moss_messages",
    "moss_list_sessions",
    "moss_get_session",
    "moss_session_history",
    "moss_session_status",
    "moss_ws_info",
    "list_peers",
    "get_peer_status",
    "get_peer_output",
    "list_peer_files",
    "read_peer_file",
    "moss_fs_list",
    "moss_fs_stat",
    "moss_fs_read",
    "moss_tmux_capture",
    "cluster_status",
    "list_cluster_sessions",
    "check_handoffs",
}


def _machine_ip() -> str:
    try:
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return ""


def public_base_url(request: Request) -> str:
    """The URL other machines should use, not the caller's localhost view."""
    configured = (os.environ.get("MOSS_PUBLIC_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    host = (request.headers.get("host") or "").strip()
    if host.startswith(("127.0.0.1", "localhost", "0.0.0.0")):
        ip = _machine_ip()
        if ip:
            host = f"{ip}:{request.url.port or 80}"
    if not host:
        return request.base_url.rstrip("/")
    return f"{request.url.scheme}://{host}"


def tool_catalog() -> list[dict]:
    try:
        from ..mcp_server import mcp
    except ImportError:
        # The SDK is optional; the panel still shows endpoint and token.
        return []

    catalog = []
    for tool in mcp._tool_manager.list_tools():
        description = (tool.description or "").strip().split("\n", 1)[0].strip()
        catalog.append({
            "name": tool.name,
            "description": description,
            "readOnly": tool.name in READ_ONLY_TOOLS,
        })
    catalog.sort(key=lambda item: (not item["readOnly"], item["name"]))
    return catalog


def connection_payload(request: Request, label: str = "default") -> dict:
    user = current_user(request)
    scope = "readonly" if label == "readonly" else mcp_auth.DEFAULT_SCOPE
    record = mcp_auth.get_token(user.user_id, user.username, label=label, scope=scope)
    token = record["token"]
    endpoint = public_base_url(request) + MCP_PATH
    authorization = f"Bearer {token}"
    return {
        "success": True,
        "endpoint": endpoint,
        "token": token,
        "maskedToken": mcp_auth.mask(token),
        "authorization": authorization,
        "owner": {"userId": user.user_id, "username": user.username},
        "label": record.get("label", "default"),
        "scope": record.get("scope", mcp_auth.DEFAULT_SCOPE),
        "createdAt": record.get("created_at") or 0,
        "lastUsedAt": record.get("last_used_at") or 0,
        "lastUsedIp": record.get("last_used_ip") or "",
        "tools": tool_catalog(),
        "claudeCommand": (
            f'claude mcp add --transport http moss {endpoint} '
            f'--header "Authorization: {authorization}"'
        ),
        "clientConfig": {
            "mcpServers": {
                "moss": {
                    "type": "http",
                    "url": endpoint,
                    "headers": {"Authorization": authorization},
                }
            }
        },
        "curlCheck": (
            f"curl -s -X POST {endpoint} -H 'Content-Type: application/json' "
            f"-H 'Accept: application/json, text/event-stream' "
            f"-H 'Authorization: {authorization}' "
            '-d \'{"jsonrpc":"2.0","id":1,"method":"initialize","params":'
            '{"protocolVersion":"2025-06-18","capabilities":{},'
            '"clientInfo":{"name":"curl","version":"1"}}}\''
        ),
    }


@router.get("/api/mcp/connect")
async def mcp_connect(request: Request, label: str = "default"):
    """Endpoint, token, client configs and tool catalog for the caller.

    ``label`` picks which of this owner's tokens to show: "default" (full
    access, unchanged) or "readonly" (mints one on first use, scoped to
    read-only tools only - enforced in mcp_server.py's write-tool guards).
    """
    return JSONResponse(connection_payload(request, label=label))


@router.post("/api/mcp/token/rotate")
async def mcp_rotate_token(request: Request, label: str = "default"):
    """Issue a new token for this label, immediately invalidating the old one."""
    user = current_user(request)
    scope = "readonly" if label == "readonly" else ""
    mcp_auth.rotate_token(user.user_id, user.username, label=label, scope=scope)
    return JSONResponse(connection_payload(request, label=label))


@router.post("/api/mcp/token/revoke")
async def mcp_revoke_token(request: Request, label: str = "default"):
    """Drop this owner's token for this label; the next connect call mints a fresh one."""
    user = current_user(request)
    removed = mcp_auth.revoke_token(user.user_id, user.username, label=label)
    return JSONResponse({"success": True, "revoked": removed})
