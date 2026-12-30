#!/usr/bin/env python3
"""MCP server for MOSS cross-session communication.

Enables Claude Code agents to discover and communicate with peer sessions
managed by MOSS. Runs as stdio transport, spawned by Claude Code.

Usage: python mcp_server.py
"""

import contextvars
import json
import os
import shutil
import stat as _stat
import time
import urllib.request
import urllib.error
import urllib.parse
import asyncio
from typing import Any
import websockets
from mcp.server.mcpserver import MCPServer

# ── Config ──────────────────────────────────────────────────────────────

MOSS_URL = os.environ.get("MOSS_URL", "http://localhost:8602")
REQUEST_TIMEOUT = float(os.environ.get("MOSS_TIMEOUT", "10"))

# Bypass proxy only for MCP's own localhost calls to MOSS — never mutate
# process-wide os.environ proxy vars (which breaks outbound HTTPS inside MOSS).
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

mcp = MCPServer("moss")

# Whose identity the tools act as. stdio callers carry CC_OWNER_* in their env;
# the HTTP transport (see mcp_http.py) sets this per request from the bearer
# token so a remote agent can only ever touch its own owner's sessions.
REQUEST_OWNER: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "moss_mcp_request_owner", default=None
)


def _require_write_scope() -> str | None:
    """Guard for tools that mutate state. Returns an error string when the
    calling token is readonly, or None to let the tool proceed.

    stdio callers have no REQUEST_OWNER (no HTTP bearer token in play) and
    keep full access - this only restricts the HTTP transport, where
    mcp_http.BearerAuthMiddleware pins a scope from the token record.
    """
    owner = REQUEST_OWNER.get()
    if owner and owner.get("scope") == "readonly":
        return "Error: this token is readonly - this tool requires a full-access MCP token."
    return None


# ── HTTP helper ─────────────────────────────────────────────────────────

def _api(method: str, path: str, body: dict | None = None) -> dict | list | str:
    """Call MOSS REST API. Returns parsed JSON or {"error": "..."}."""
    url = MOSS_URL.rstrip("/") + path
    data = json.dumps(body).encode() if body else None
    headers = {"Content-Type": "application/json"} if body else {}
    headers.update(_owner_headers_public())
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _NO_PROXY_OPENER.open(req, timeout=REQUEST_TIMEOUT) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read())
        except Exception:
            detail = {"error": f"HTTP {e.code}"}
        return detail if isinstance(detail, dict) else {"error": str(detail)}
    except urllib.error.URLError as e:
        return {"error": f"Connection failed ({e.reason}) - is MOSS running on {MOSS_URL}?"}
    except Exception as e:
        return {"error": str(e)}


def _api_text(path: str) -> str:
    """Fetch raw text from MOSS."""
    url = MOSS_URL.rstrip("/") + path
    req = urllib.request.Request(url)
    for key, value in _owner_headers_public().items():
        req.add_header(key, value)
    try:
        with _NO_PROXY_OPENER.open(req, timeout=REQUEST_TIMEOUT) as resp:
            content = resp.read(1024 * 1024)  # 1MB limit
            return content.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return f"[Error: HTTP {e.code}]"
    except Exception as e:
        return f"[Error: {e}]"


def _quote(value: str) -> str:
    return urllib.parse.quote(value or "", safe="")


def _json(data: Any, indent: int | None = None) -> str:
    return json.dumps(data, ensure_ascii=False, indent=indent)


def _normalize_harness(harness: str) -> str:
    value = (harness or "").strip().lower()
    aliases = {
        "claude-code": "claude",
        "claude_code": "claude",
        "cc": "claude",
        "openai-codex": "codex",
        "antigravity": "agy",
        "antigravity-cli": "agy",
        "hermes-agent": "hermes",
        "hermes_agent": "hermes",
    }
    value = aliases.get(value, value)
    if value not in {"claude", "codex", "agy", "hermes"}:
        raise ValueError(f"unsupported harness: {harness!r}; expected claude/codex/agy/hermes")
    return value


def _session_query(harness: str = "") -> str:
    harness = (harness or "").strip()
    return f"?harness={_quote(harness)}" if harness else ""


def _owner_headers_public() -> dict:
    """Owner headers for the MOSS API: request identity first, env as fallback."""
    owner = REQUEST_OWNER.get()
    if owner and owner.get("user_id") and owner.get("username"):
        return {
            "X-MOSS-User-Id": str(owner["user_id"]),
            "X-MOSS-Username": str(owner["username"]),
        }
    if os.environ.get("CC_OWNER_USER_ID") and os.environ.get("CC_OWNER_USERNAME"):
        return {
            "X-MOSS-User-Id": os.environ["CC_OWNER_USER_ID"],
            "X-MOSS-Username": os.environ["CC_OWNER_USERNAME"],
        }
    return {}


def _ui_url(session_id: str = "", harness: str = "") -> str:
    base = MOSS_URL.rstrip("/")
    params = []
    if session_id:
        params.append(("session", session_id))
    if harness:
        params.append(("harness", harness))
    return base + (("?" + urllib.parse.urlencode(params)) if params else "")


def _ws_url(session_id: str, harness: str = "") -> str:
    normalized = _normalize_harness(harness) if harness else ""
    base = MOSS_URL.rstrip("/")
    ws_base = base.replace("http://", "ws://", 1).replace("https://", "wss://", 1)
    if session_id.startswith("tmux:"):
        return ""
    if normalized == "codex":
        return ws_base + f"/ws/codex/{_quote(session_id)}"
    if normalized in {"", "claude"}:
        return ws_base + f"/ws/chat/{_quote(session_id)}"
    return ""


def _settings_body_for_harness(
    harness: str,
    api_base_url: str = "",
    sk: str = "",
    model: str = "",
    provider: str = "",
    api_backend: str = "",
    context_window: str = "",
) -> dict:
    prefix = _normalize_harness(harness)
    body: dict[str, str] = {}
    if api_base_url:
        body[f"{prefix}_base_url"] = api_base_url
    if sk:
        body[f"{prefix}_api_key"] = sk
    if model:
        body[f"{prefix}_model"] = model
    if prefix == "codex" and provider:
        body["codex_provider"] = provider
    return body


def _redact_session(item: dict) -> dict:
    keep = {
        "sessionId", "localSessionId", "globalSessionId", "harness", "kind",
        "cwd", "cwdShort", "alive", "status", "title", "tmuxSession",
        "inTmux", "ownerUserId", "ownerUsername", "lastActivity",
        "messageCount", "lastUserMessage", "capabilities", "fleetNodeId",
        "fleetNodeName", "accessLevel", "hasHistory", "jsonlPath", "statusLine",
    }
    out = {k: v for k, v in item.items() if k in keep and v is not None}
    if "lastUserMessage" in out:
        out["lastUserMessage"] = str(out["lastUserMessage"])[:300]
    return out


# ── Self-identification ─────────────────────────────────────────────────

def _find_self_pid() -> int | None:
    """Walk up process tree to find the Claude/Codex process that spawned us."""
    pid = os.getpid()
    for _ in range(5):
        try:
            with open(f"/proc/{pid}/status") as f:
                ppid = None
                for line in f:
                    if line.startswith("PPid:"):
                        ppid = int(line.split()[1])
                        break
            if ppid is None or ppid <= 1:
                break
            # Check if parent is an agent process.
            try:
                with open(f"/proc/{ppid}/comm") as f:
                    name = f.read().strip()
                if name in ("claude", "codex"):
                    return ppid
            except OSError:
                pass
            pid = ppid
        except (OSError, ValueError):
            break
    return None


_SELF_PID = _find_self_pid()


def _self_identity() -> dict:
    """Resolve the calling harness to MOSS metadata without guessing a UUID."""
    hint = os.environ.get("MOSS_SESSION_HINT", "")
    tmux_name = os.environ.get("CC_TMUX_NAME", "")
    harness = os.environ.get("CC_AGENT_TYPE", "")
    # Pi/Dell-Pi expose their native session directly, but do not necessarily
    # inherit CC_TMUX_NAME. Recover only the controlled MOSS hint shape; never
    # infer identity from cwd/title.
    hint_parts = hint.split(":", 3)
    if len(hint_parts) == 4 and hint_parts[0] == "local" and hint_parts[2] == "tmux":
        harness = harness or hint_parts[1]
        tmux_name = tmux_name or hint_parts[3]
    native_ids = {
        str(os.environ.get(name) or "").strip()
        for name in ("MOSS_NATIVE_SESSION_ID", "PI_SESSION_ID", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID")
    }
    native_ids.discard("")
    sessions = _api("GET", f"/api/agent/sessions?harness={_quote(harness)}" if harness else "/api/agent/sessions")
    raw = sessions.get("sessions", []) if isinstance(sessions, dict) else sessions
    candidates = [item for item in raw if isinstance(item, dict)]
    match = next((item for item in candidates if native_ids.intersection({
        str(item.get("sessionId") or ""), str(item.get("localSessionId") or "")
    })), None)
    if not match:
        match = next((item for item in candidates if tmux_name and (
            item.get("tmuxSession") == tmux_name or item.get("inTmux") == tmux_name or
            str(item.get("tmuxSession") or item.get("inTmux") or "").split(":", 1)[0] == tmux_name.split(":", 1)[0]
        )), None)
    if not match and _SELF_PID is not None:
        match = next((item for item in candidates if item.get("pid") == _SELF_PID), None)
    if match:
        identity = {
            "success": True,
            "sessionId": match.get("sessionId"),
            "localSessionId": match.get("localSessionId") or match.get("sessionId"),
            "globalSessionId": match.get("globalSessionId"),
            "harness": match.get("harness") or harness,
            "tmuxSession": match.get("tmuxSession") or tmux_name,
            "cwd": match.get("cwd", ""),
            "ownerUserId": match.get("ownerUserId") or os.environ.get("CC_OWNER_USER_ID", ""),
            "ownerUsername": match.get("ownerUsername") or os.environ.get("CC_OWNER_USERNAME", ""),
            "mossUrl": MOSS_URL,
        }
        sid = identity["localSessionId"]
        context = _api("GET", f"/api/agent/sessions/{_quote(sid)}/context?harness={_quote(identity['harness'])}")
        if isinstance(context, dict) and context.get("success"):
            identity["groups"] = context.get("groups") or []
            identity["group"] = context.get("group")
            identity["groupSemantics"] = context.get("groupSemantics")
        return identity
    return {
        "success": False,
        "sessionHint": hint or (f"local:{harness}:tmux:{tmux_name}" if tmux_name else ""),
        "harness": harness,
        "tmuxSession": tmux_name,
        "mossUrl": MOSS_URL,
        "error": "Current process is not associated with a discovered MOSS session",
    }


# ── MCP Tools ───────────────────────────────────────────────────────────

@mcp.resource(
    "ui://moss/session-panel.html",
    name="moss_session_panel",
    title="MOSS Session Panel",
    description="Embeddable MOSS panel for MCP Apps hosts.",
    mime_type="text/html;profile=mcp-app",
    meta={
        "openai/widgetDescription": "Interactive MOSS session panel.",
        "openai/widgetPrefersBorder": True,
        "openai/widgetCSP": {
            "connect_domains": [MOSS_URL.rstrip("/")],
            "resource_domains": [MOSS_URL.rstrip("/")],
        },
    },
)
def moss_session_panel_resource() -> str:
    """Embedded MOSS panel shown by MCP Apps-capable hosts."""
    src = MOSS_URL.rstrip("/")
    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <style>
    html,body{{margin:0;width:100%;height:100%;background:#fff;font-family:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}}
    .wrap{{display:flex;flex-direction:column;height:100%;min-height:420px}}
    .bar{{display:flex;align-items:center;gap:10px;padding:8px 10px;border-bottom:1px solid #e5e7eb;background:#fafafa;font-size:12px;color:#4b5563}}
    .bar strong{{color:#111827;font-size:13px}}
    .bar a{{color:#2563eb;text-decoration:none}}
    iframe{{border:0;flex:1;width:100%;min-height:0;background:white}}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="bar">
      <strong>MOSS</strong>
      <span>{src}</span>
      <a href="{src}" target="_blank" rel="noreferrer">Open full UI</a>
    </div>
    <iframe src="{src}" title="MOSS" sandbox="allow-same-origin allow-scripts allow-forms allow-downloads allow-popups"></iframe>
  </div>
</body>
</html>"""


@mcp.tool(
    meta={
        "ui": {"resourceUri": "ui://moss/session-panel.html"},
        "openai/outputTemplate": "ui://moss/session-panel.html",
    }
)
def moss_open_ui(session_id: str = "", harness: str = "") -> str:
    """Open or embed the MOSS UI.

    MCP Apps-capable clients can render the MOSS panel iframe from the attached
    UI resource. Other clients can use the returned URL directly.

    Args:
        session_id: optional session to deep link.
        harness: optional harness filter/deep-link hint.
    """
    normalized = _normalize_harness(harness) if harness else ""
    return _json({
        "success": True,
        "url": _ui_url(session_id, normalized),
        "resourceUri": "ui://moss/session-panel.html",
        "mcpApp": True,
    }, indent=2)


@mcp.tool()
def moss_harnesses() -> str:
    """List harnesses supported by this MOSS MCP.

    Harness ids can be passed to create/list/send/history/status tools.
    """
    return _json({
        "harnesses": [
            {"id": "claude", "name": "Claude Code", "supportsWebSocket": True},
            {"id": "codex", "name": "Codex", "supportsWebSocket": True},
            {"id": "agy", "name": "Antigravity", "supportsWebSocket": False, "creatable": True},
            {"id": "hermes", "name": "Hermes", "supportsWebSocket": False, "creatable": True},
        ],
        "defaultBaseUrl": MOSS_URL,
    }, indent=2)


@mcp.tool()
def moss_whoami() -> str:
    """Return the current harness session identity and reply address."""
    return _json(_self_identity(), indent=2)


@mcp.tool()
def moss_messages(reply_to: str = "", limit: int = 50, unread_only: bool = False) -> str:
    """Poll durable inter-agent message replies without relying on the main prompt context."""
    query = urllib.parse.urlencode({"replyTo": reply_to, "limit": max(1, min(200, int(limit))), "unreadOnly": str(bool(unread_only)).lower()})
    return _json(_api("GET", f"/api/messages?{query}"), indent=2)


@mcp.tool()
def moss_reply(request_id: str, recipient_session_id: str, message: str, harness: str = "", sender_session_id: str = "") -> str:
    """Reply to a MOSS message using its request id; recipient can poll moss_messages."""
    if (err := _require_write_scope()) is not None:
        return err
    body = {"requestId": request_id, "recipientSessionId": recipient_session_id, "message": message,
            "harness": harness, "senderSessionId": sender_session_id or _self_identity().get("sessionId", "")}
    return _json(_api("POST", "/api/messages/reply", body), indent=2)


@mcp.tool()
def moss_configure_harness(
    harness: str,
    api_base_url: str = "",
    sk: str = "",
    model: str = "",
    provider: str = "",
    api_backend: str = "",
    context_window: str = "",
) -> str:
    """Configure owner-scoped harness credentials for future MOSS-created sessions.

    The secret is sent to MOSS's per-owner secret store and is not written into
    tmux scrollback. Use this before moss_create_session when a specific user or
    external agent needs its own quota/key.

    Args:
        harness: claude, codex, agy, or hermes.
        api_base_url: OpenAI/Anthropic-compatible API base URL.
        sk: API key / SK. Omit to keep existing key.
        model: optional model name.
        provider: Codex provider name, defaults server-side when omitted.
        api_backend: unused; kept for call compatibility.
        context_window: unused; kept for call compatibility.
    """
    if (err := _require_write_scope()) is not None:
        return err
    try:
        normalized = _normalize_harness(harness)
    except ValueError as exc:
        return _json({"success": False, "error": str(exc)})
    body = _settings_body_for_harness(normalized, api_base_url, sk, model, provider, api_backend, context_window)
    if not body:
        data = _api("GET", "/api/settings/agents")
        return _json(data, indent=2)
    data = _api("POST", "/api/settings/agents", body)
    if isinstance(data, dict) and data.get("ok"):
        current = _api("GET", "/api/settings/agents")
        if isinstance(current, dict):
            return _json({"success": True, "harness": normalized, "settings": current.get(normalized, {})}, indent=2)
    return _json(data, indent=2)


@mcp.tool()
def moss_create_session(
    harness: str,
    work_dir: str,
    name: str = "",
    initial_prompt: str = "",
    resume_session_id: str = "",
    dangerous_mode: bool = False,
    headless: bool = False,
    api_base_url: str = "",
    sk: str = "",
    model: str = "",
    provider: str = "",
) -> str:
    """Create a real MOSS-managed agent session.

    Optionally stores owner-scoped API config first when api_base_url/sk/model
    are provided, then starts the selected harness in tmux via Agent Bridge.

    Args:
        harness: claude, codex, agy, or hermes.
        work_dir: working directory for the session.
        name: optional tmux/session name.
        initial_prompt: optional prompt sent at startup when harness supports it.
        resume_session_id: optional upstream harness resume id.
        dangerous_mode: start with permissive agent mode where supported.
        headless: start a headless RPC session (no TUI) where supported.
        api_base_url: optional per-owner API base URL.
        sk: optional per-owner API key.
        model: optional per-owner model.
        provider: optional Codex provider.
    """
    if (err := _require_write_scope()) is not None:
        return err
    try:
        normalized = _normalize_harness(harness)
    except ValueError as exc:
        return _json({"success": False, "error": str(exc)})
    if not work_dir:
        return _json({"success": False, "error": "work_dir is required"})
    config_body = _settings_body_for_harness(normalized, api_base_url, sk, model, provider)
    config_result = None
    if config_body:
        config_result = _api("POST", "/api/settings/agents", config_body)
        if isinstance(config_result, dict) and config_result.get("error"):
            return _json({"success": False, "error": "failed to configure harness", "detail": config_result})
    body = {
        "agentType": normalized,
        "workDir": work_dir,
        "name": name,
        "resumeSessionId": resume_session_id,
        "dangerousMode": dangerous_mode,
    }
    if headless:
        body["headless"] = True
    if model:
        body["model"] = model
    if initial_prompt:
        body["prompt"] = initial_prompt
    data = _api("POST", "/api/agent/sessions", body)
    if isinstance(data, dict):
        data.setdefault("harness", normalized)
        if config_body:
            data["configuredCredentials"] = bool(config_result)
    return _json(data, indent=2)


@mcp.tool()
def moss_list_sessions(harness: str = "", include_dead: bool = False, owner_only: bool = True) -> str:
    """Discover MOSS-managed sessions.

    Args:
        harness: optional harness filter: claude/codex/dell-pi.
        include_dead: include history-only/dead sessions.
        owner_only: kept for clarity; MOSS API always applies owner isolation.

    Returns redacted session metadata. Use sessionId+harness with other tools.
    """
    query = {
        "include_dead": str(bool(include_dead)).lower(),
    }
    if harness:
        try:
            query["harness"] = _normalize_harness(harness)
        except ValueError as exc:
            return _json({"success": False, "error": str(exc)})
    qs = urllib.parse.urlencode(query)
    data = _api("GET", f"/api/agent/sessions?{qs}")
    if isinstance(data, dict) and "error" in data:
        return _json(data)
    raw_sessions = data.get("sessions", []) if isinstance(data, dict) else data
    sessions = [_redact_session(s) for s in raw_sessions if isinstance(s, dict)]
    for s in raw_sessions:
        if not isinstance(s, dict) or not s.get("alive"):
            continue
        if _SELF_PID is not None and s.get("pid") == _SELF_PID:
            key = s.get("sessionId")
            for item in sessions:
                if item.get("sessionId") == key:
                    item["isSelf"] = True
    return _json({"success": True, "ownerOnly": owner_only, "sessions": sessions}, indent=2)


@mcp.tool()
def moss_get_session(session_id: str, harness: str = "") -> str:
    """Get one session's metadata.

    Args:
        session_id: local session id such as UUID or tmux:name.
        harness: optional harness hint; recommended for tmux:name ids.
    """
    query = _session_query(_normalize_harness(harness) if harness else "")
    data = _api("GET", f"/api/agent/sessions/{_quote(session_id)}{query}")
    if isinstance(data, dict) and "error" not in data:
        data = _redact_session(data)
    return _json(data, indent=2)


@mcp.tool()
def moss_send_http(session_id: str, message: str, harness: str = "") -> str:
    """Send a message to a MOSS session through the HTTP Agent Bridge API.

    This is the most robust transport for external agents. It returns after
    delivery/queueing; call moss_session_status and moss_session_history to follow
    progress.
    """
    if (err := _require_write_scope()) is not None:
        return err
    if not message.strip():
        return _json({"success": False, "error": "message is required"})
    query = _session_query(_normalize_harness(harness) if harness else "")
    identity = _self_identity()
    data = _api("POST", f"/api/agent/sessions/{_quote(session_id)}/send{query}", {"message": message, "senderSessionId": identity.get("sessionId", "")})
    return _json(data, indent=2)


@mcp.tool()
def moss_session_history(session_id: str, harness: str = "", limit: int = 50, offset: int = 0, simplify: bool = True) -> str:
    """Read recent conversation history from a MOSS session.

    Args:
        session_id: target session id.
        harness: optional harness hint; recommended for tmux:name ids.
        limit: number of messages, 1-200.
        offset: pagination offset from the tail.
        simplify: return role/text only for easier agent consumption.
    """
    limit = max(1, min(200, int(limit)))
    offset = max(0, int(offset))
    query_items = {"limit": str(limit), "offset": str(offset)}
    if harness:
        query_items["harness"] = _normalize_harness(harness)
    query = urllib.parse.urlencode(query_items)
    data = _api("GET", f"/api/agent/sessions/{_quote(session_id)}/history?{query}")
    if isinstance(data, dict) and "error" in data:
        return _json(data)
    if not simplify or not isinstance(data, dict):
        return _json(data, indent=2)
    simplified = []
    for m in data.get("messages", []):
        if not isinstance(m, dict):
            continue
        entry = {"role": m.get("role", "unknown")}
        if m.get("timestamp"):
            entry["timestamp"] = m.get("timestamp")
        texts = []
        if isinstance(m.get("content"), str):
            texts.append(m["content"])
        elif isinstance(m.get("content"), list):
            for part in m["content"]:
                if isinstance(part, dict):
                    texts.append(part.get("text") or part.get("content") or "")
        for part in m.get("parts") or []:
            if isinstance(part, dict) and part.get("type") == "text":
                texts.append(part.get("text") or "")
            elif isinstance(part, dict) and part.get("type") == "tool_use":
                texts.append(f"[tool: {part.get('name', '?')}]")
        entry["text"] = "\n".join(t for t in texts if t)[:8000]
        simplified.append(entry)
    return _json({
        "success": True,
        "sessionId": data.get("sessionId"),
        "harness": data.get("harness") or harness,
        "messages": simplified,
        "hasMore": data.get("hasMore", False),
    }, indent=2)


@mcp.tool()
def moss_session_status(session_id: str, harness: str = "") -> str:
    """Check session status/waiting state."""
    query = _session_query(_normalize_harness(harness) if harness else "")
    data = _api("GET", f"/api/agent/sessions/{_quote(session_id)}/status{query}")
    return _json(data, indent=2)


@mcp.tool()
def moss_interrupt_session(session_id: str, harness: str = "") -> str:
    """Interrupt a running session when the harness supports it."""
    if (err := _require_write_scope()) is not None:
        return err
    query = _session_query(_normalize_harness(harness) if harness else "")
    data = _api("POST", f"/api/agent/sessions/{_quote(session_id)}/interrupt{query}", {})
    return _json(data, indent=2)


@mcp.tool()
def moss_kill_session(session_id: str, harness: str = "") -> str:
    """Kill a MOSS-managed session. Requires owner/manage permission."""
    if (err := _require_write_scope()) is not None:
        return err
    query = _session_query(_normalize_harness(harness) if harness else "")
    data = _api("DELETE", f"/api/agent/sessions/{_quote(session_id)}{query}")
    return _json(data, indent=2)


@mcp.tool()
def moss_ws_info(session_id: str, harness: str = "") -> str:
    """Return WebSocket endpoint/protocol for streaming communication.

    MCP itself runs over stdio, so this tool gives an external agent the exact
    ws URL and message schema it can use. Claude and Codex expose live chat
    sockets; tmux-only ids and Dell-Pi should use moss_send_http + polling.
    """
    try:
        normalized = _normalize_harness(harness) if harness else ""
    except ValueError as exc:
        return _json({"success": False, "error": str(exc)})
    url = _ws_url(session_id, normalized)
    if not url and session_id.startswith("tmux:"):
        return _json({
            "success": False,
            "reason": "tmux fallback sessions do not expose live WebSocket; use moss_send_http and moss_session_history polling",
            "sessionId": session_id,
            "harness": normalized,
        }, indent=2)
    if not url:
        return _json({
            "success": False,
            "reason": f"{normalized} currently uses HTTP/tmux polling rather than WebSocket streaming",
            "sessionId": session_id,
            "harness": normalized,
        }, indent=2)
    return _json({
        "success": True,
        "url": url,
        "headers": _owner_headers_public(),
        "send": {"type": "send_message", "message": "your prompt"},
        "cancel": {"type": "cancel"},
        "receiveTypes": ["ping", "processing_start", "streaming_start", "text_delta", "live_message", "streaming_end", "waiting_for_input", "error"],
    }, indent=2)


async def _send_ws_once(url: str, message: str, timeout_seconds: float, max_events: int) -> dict:
    headers = _owner_headers_public()
    events: list[dict] = []
    async with websockets.connect(
        url,
        additional_headers=headers or None,
        open_timeout=min(10, timeout_seconds),
        ping_interval=None,
        proxy=None,
    ) as ws:
        await ws.send(json.dumps({"type": "send_message", "message": message}, ensure_ascii=False))
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while len(events) < max_events:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            try:
                event = json.loads(raw)
            except Exception:
                event = {"type": "raw", "data": str(raw)}
            events.append(event)
            if event.get("type") in {"streaming_end", "done", "error"}:
                break
    return {"success": True, "url": url, "events": events}


@mcp.tool()
def moss_send_ws(session_id: str, message: str, harness: str = "", timeout_seconds: float = 30, max_events: int = 80) -> str:
    """Send a message through a live MOSS WebSocket and collect stream events.

    Prefer moss_send_http for fire-and-forget robustness. Use this when an
    external agent wants live deltas from Claude/Codex sessions.
    """
    if (err := _require_write_scope()) is not None:
        return err
    if not message.strip():
        return _json({"success": False, "error": "message is required"})
    try:
        normalized = _normalize_harness(harness) if harness else ""
        url = _ws_url(session_id, normalized)
    except ValueError as exc:
        return _json({"success": False, "error": str(exc)})
    if not url:
        return _json({
            "success": False,
            "error": "WebSocket unavailable for this session/harness; use moss_send_http",
            "sessionId": session_id,
            "harness": normalized,
        }, indent=2)
    try:
        result = asyncio.run(_send_ws_once(url, message, max(1.0, float(timeout_seconds)), max(1, int(max_events))))
    except Exception as exc:
        result = {"success": False, "error": str(exc), "url": url}
    return _json(result, indent=2)


@mcp.tool()
def list_peers(harness: str = "") -> str:
    """Compatibility alias for moss_list_sessions."""
    return moss_list_sessions(harness=harness, include_dead=False)


@mcp.tool()
def send_to_peer(session_id: str, message: str) -> str:
    """Send a message to another Claude/Codex session.

    The message is queued and delivered asynchronously. For tmux sessions,
    it enters a FIFO queue processed one at a time.

    IMPORTANT: This is async. Use get_peer_status() to check completion,
    then get_peer_output() to read the response.

    Args:
        session_id: target sessionId (from list_peers)
        message: the message text to send
    """
    if (err := _require_write_scope()) is not None:
        return err
    if session_id.count(":") >= 2:
        data = _api("POST", f"/api/cluster/sessions/{_quote(session_id)}/send", {"message": message, "senderSessionId": _self_identity().get("sessionId", "")})
    else:
        data = _api("POST", f"/api/agent/sessions/{_quote(session_id)}/send", {"message": message, "senderSessionId": _self_identity().get("sessionId", "")})
    return json.dumps(data, ensure_ascii=False)


@mcp.tool()
def get_peer_output(session_id: str, limit: int = 20) -> str:
    """Get recent conversation messages from a peer session.

    Returns the most recent messages including user inputs and assistant
    responses. Useful for reading a peer's work or its response to your message.

    Args:
        session_id: target sessionId (from list_peers)
        limit: max messages to return (1-100, default 20)
    """
    limit = max(1, min(100, limit))
    if session_id.count(":") >= 2:
        data = _api("GET", f"/api/cluster/sessions/{_quote(session_id)}/history?limit={limit}&offset=0")
    else:
        data = _api("GET", f"/api/agent/sessions/{_quote(session_id)}/history?limit={limit}&offset=0")
    if isinstance(data, dict) and "error" in data:
        return json.dumps(data)
    # Simplify message format for readability
    messages = data.get("messages", [])
    simplified = []
    for m in messages:
        entry = {"role": m.get("role", "unknown")}
        # Extract text content
        if isinstance(m.get("content"), str):
            entry["text"] = m["content"][:5000]
        elif isinstance(m.get("content"), list):
            texts = []
            for part in m["content"]:
                if isinstance(part, dict) and part.get("type") == "text":
                    texts.append(part.get("text", ""))
                elif isinstance(part, dict) and part.get("type") == "tool_use":
                    texts.append(f"[tool: {part.get('name', '?')}]")
            entry["text"] = "\n".join(texts)[:5000]
        elif isinstance(m.get("parts"), list):
            # Assistant messages from parse_history use "parts" instead of "content"
            texts = []
            for part in m["parts"]:
                if isinstance(part, dict) and part.get("type") == "text":
                    texts.append(part.get("text", ""))
                elif isinstance(part, dict) and part.get("type") == "tool_use":
                    texts.append(f"[tool: {part.get('name', '?')}]")
            entry["text"] = "\n".join(texts)[:5000]
        simplified.append(entry)
    return json.dumps(simplified, ensure_ascii=False)


@mcp.tool()
def get_peer_status(session_id: str) -> str:
    """Check a peer session's current status.

    Returns:
    - idle: ready for new messages
    - busy: actively processing (includes elapsed time and active message)
    - waiting_for_input: blocked on permission/approval prompt
    - unknown: could not determine

    Also shows queued message count.

    Args:
        session_id: target sessionId (from list_peers)
    """
    result = {"status": "unknown", "queuedCount": 0}

    if session_id.count(":") >= 2:
        status = _api("GET", f"/api/cluster/sessions/{_quote(session_id)}/status")
    else:
        status = _api("GET", f"/api/agent/sessions/{_quote(session_id)}/status")
    if isinstance(status, dict) and status.get("status") == "waiting_for_input":
        waiting = status.get("waiting") or {}
        result["status"] = "waiting_for_input"
        result["kind"] = waiting.get("kind")
        result["message"] = waiting.get("message")
        if waiting.get("choices"):
            result["choices"] = waiting["choices"]
        return json.dumps(result, ensure_ascii=False)

    if isinstance(status, dict) and status.get("status") in ("history_only", "busy", "idle"):
        result["status"] = status.get("status")
        result["kind"] = status.get("kind")
        result["tmuxSession"] = status.get("tmuxSession")

    # Check queue for active/pending Claude tmux work
    queue = _api("GET", "/api/queue")
    if isinstance(queue, list):
        for entry in queue:
            if entry.get("sessionId") == session_id:
                if entry.get("active"):
                    result["status"] = "busy"
                    result["activeMessage"] = entry["active"].get("message", "")[:200]
                    result["elapsed"] = entry.get("elapsed")
                else:
                    result["status"] = "idle"
                result["queuedCount"] = len(entry.get("queued", []))
                return json.dumps(result, ensure_ascii=False)

    if result["status"] == "unknown":
        result["status"] = "idle"
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
def list_peer_files(session_id: str, path: str = "") -> str:
    """Browse files in a peer session's working directory.

    Args:
        session_id: target sessionId (from list_peers)
        path: relative subdir path (empty for root)

    Returns file listing with name, type (dir/image/html/text/other), size, mtime.
    """
    encoded_path = _quote(path)
    data = _api("GET", f"/api/files/{session_id}?path={encoded_path}")
    return json.dumps(data, ensure_ascii=False)


@mcp.tool()
def read_peer_file(session_id: str, path: str) -> str:
    """Read a text file from a peer session's working directory.

    Returns file content as text. Binary files or files >1MB are truncated/rejected.

    Args:
        session_id: target sessionId (from list_peers)
        path: relative file path within the session's working directory
    """
    encoded_path = _quote(path)
    return _api_text(f"/api/files/{session_id}/raw?path={encoded_path}")


@mcp.tool()
def share_local_file(path: str, ttl_hours: float = 24) -> str:
    """Create a rendered, externally reachable URL for one local file.

    The managed MOSS sidecar uses the MOSS Python environment, an unused 8xxx
    port, and the first address returned by ``hostname -i``. Markdown and
    common text formats render in the browser; every share also has a direct
    download URL.

    Args:
        path: absolute or home-relative path to the local file
        ttl_hours: link lifetime in hours (default 24, maximum 168)
    """
    if (err := _require_write_scope()) is not None:
        return err
    data = _api("POST", "/api/file-shares", {
        "path": os.path.abspath(os.path.expanduser(path)),
        "ttlSeconds": max(1, min(float(ttl_hours), 168)) * 3600,
    })
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
def cluster_status() -> str:
    """Return the current MOSS multi-master cluster status.

    Shows this node, joined peers, and node resource summaries. Use this to
    understand which MOSS nodes are in the cluster before routing by globalSessionId.
    """
    data = _api("GET", "/api/cluster/status")
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
def cluster_join(peer_url: str, token: str = "") -> str:
    """Join this MOSS node to another MOSS node.

    After joining, both nodes learn about each other. If the peer already knows
    other MOSS nodes, this node is propagated to them as well.

    Args:
        peer_url: existing MOSS base URL, e.g. http://192.0.2.10:8602
        token: cluster token when MOSS_CLUSTER_SECRET is configured
    """
    if (err := _require_write_scope()) is not None:
        return err
    body = {"url": peer_url}
    if token:
        body["token"] = token
    data = _api("POST", "/api/cluster/join-remote", body)
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
def list_cluster_sessions(include_dead: bool = False, harness: str = "") -> str:
    """List sessions across all joined MOSS nodes.

    Returns globalSessionId for each session. Use globalSessionId for precise
    cross-node communication.
    """
    query = f"include_dead={str(include_dead).lower()}"
    if harness:
        query += f"&harness={_quote(harness)}"
    data = _api("GET", f"/api/cluster/sessions?{query}")
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
def send_to_global_session(global_session_id: str, message: str) -> str:
    """Send a message to a session by globalSessionId.

    Args:
        global_session_id: node:harness:session id from list_cluster_sessions
        message: message text to send
    """
    if (err := _require_write_scope()) is not None:
        return err
    data = _api("POST", f"/api/cluster/sessions/{_quote(global_session_id)}/send", {"message": message})
    return json.dumps(data, ensure_ascii=False)


@mcp.tool()
def create_handoff(goal: str = "", remaining: list[str] | None = None, decisions: list[str] | None = None, files: list[str] | None = None, notes: str = "") -> str:
    """Create a handoff document for this session so another agent can pick up the work.

    Call this when your context is getting large, you're about to be replaced,
    or the user asks you to hand off work.

    Args:
        goal: what you were trying to accomplish
        remaining: list of things still left to do
        decisions: key decisions made and why
        files: important file paths
        notes: anything the next agent should know
    """
    if (err := _require_write_scope()) is not None:
        return err
    my_pid = _find_self_pid()
    sessions = _api("GET", "/api/sessions")
    if isinstance(sessions, dict) and "error" in sessions:
        return f"Error: {sessions['error']}"
    my_session = None
    if isinstance(sessions, list):
        for s in sessions:
            if s.get("pid") == my_pid:
                my_session = s
                break
    if not my_session:
        return "Error: could not identify own session"
    body = {}
    if goal:
        body["goal"] = goal
    if remaining:
        body["remaining"] = remaining
    if decisions:
        body["decisions"] = decisions
    if files:
        body["files"] = files
    if notes:
        body["notes"] = notes
    result = _api("POST", f"/api/handoff/{my_session['sessionId']}", body)
    if isinstance(result, dict) and "error" in result:
        return f"Error: {result['error']}"
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def check_handoffs(cwd: str = "", status: str = "pending") -> str:
    """Check for pending handoffs — work left behind by dead or replaced sessions.

    Call this at startup or when looking for work to continue.

    Args:
        cwd: filter by project directory (empty = all projects)
        status: filter by status (pending/claimed/completed)
    """
    params = []
    if cwd:
        params.append(f"cwd={urllib.request.quote(cwd, safe='')}")
    if status:
        params.append(f"status={status}")
    query = "?" + "&".join(params) if params else ""
    result = _api("GET", f"/api/handoff{query}")
    if isinstance(result, dict) and "error" in result:
        return f"Error: {result['error']}"
    if not result:
        return "No pending handoffs found."
    lines = []
    for h in result:
        lines.append(f"- [{h.get('source_name') or h['session_id'][:8]}] {h.get('goal', '(no goal)')}")
        if h.get("remaining"):
            lines.append(f"  Remaining: {', '.join(h['remaining'][:3])}")
        lines.append(f"  Claim: POST /api/handoff/{h['session_id']}/claim")
    return "\n".join(lines)


@mcp.tool()
def claim_handoff(session_id: str) -> str:
    """Claim a pending handoff, marking it as yours to continue.

    Args:
        session_id: the session_id of the handoff to claim (from check_handoffs)
    """
    if (err := _require_write_scope()) is not None:
        return err
    my_pid = _find_self_pid()
    sessions = _api("GET", "/api/sessions")
    my_id = ""
    if isinstance(sessions, list):
        for s in sessions:
            if s.get("pid") == my_pid:
                my_id = s["sessionId"]
                break
    if not my_id:
        my_id = f"pid-{my_pid or 'unknown'}"
    result = _api("POST", f"/api/handoff/{session_id}/claim", {"claimer_id": my_id})
    if isinstance(result, dict) and "error" in result:
        return f"Error: {result['error']}"
    return json.dumps(result, ensure_ascii=False, indent=2)


# ── Local filesystem tools ──────────────────────────────────────────

# The MOSS host's real filesystem, addressed by absolute path. Designed for
# cross-machine / cross-session work: a remote agent holding this owner's MCP
# token can inspect and stage files next to MOSS-managed sessions (gpfs paths,
# logs, datasets) without shelling into the box.

FS_READ_MAX_BYTES = 2 * 1024 * 1024      # per moss_fs_read call
FS_WRITE_MAX_BYTES = 16 * 1024 * 1024    # per moss_fs_write call
FS_LIST_MAX_ENTRIES = 2000
FS_TRASH_DIR = os.path.join(
    os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "fs_trash"
)


def _fs_path(path: str) -> str:
    """Expand and normalize a caller-supplied path; reject empty/relative."""
    value = str(path or "").strip()
    if not value:
        raise ValueError("path is required")
    expanded = os.path.abspath(os.path.expanduser(value))
    if not os.path.isabs(expanded):
        raise ValueError(f"path must be absolute: {path!r}")
    return expanded


def _fs_entry(path: str) -> dict:
    try:
        st = os.lstat(path)
    except OSError:
        return {"path": path, "exists": False}
    mode = st.st_mode
    if _stat.S_ISLNK(mode):
        kind = "symlink"
    elif _stat.S_ISDIR(mode):
        kind = "dir"
    elif _stat.S_ISREG(mode):
        kind = "file"
    else:
        kind = "other"
    entry: dict[str, Any] = {
        "path": path,
        "exists": True,
        "type": kind,
        "size": st.st_size,
        "mtime": int(st.st_mtime),
    }
    if kind == "symlink":
        try:
            entry["target"] = os.readlink(path)
        except OSError:
            pass
    return entry


@mcp.tool()
def moss_fs_list(path: str) -> str:
    """List one directory on the MOSS host's local filesystem.

    Read-only. Use absolute paths (gpfs /home/..., /root/..., etc.).
    Returns entries sorted dirs-first with type, size and mtime.
    For a single file's metadata use moss_fs_stat.
    """
    try:
        target = _fs_path(path)
    except ValueError as exc:
        return _json({"success": False, "error": str(exc)})
    if not os.path.isdir(target):
        return _json({"success": False, "error": f"not a directory: {target}"})
    try:
        names = os.listdir(target)
    except OSError as exc:
        return _json({"success": False, "error": f"{type(exc).__name__}: {exc}"})
    names.sort(key=lambda n: (not os.path.isdir(os.path.join(target, n)), n))
    truncated = len(names) > FS_LIST_MAX_ENTRIES
    entries = [_fs_entry(os.path.join(target, n)) for n in names[:FS_LIST_MAX_ENTRIES]]
    return _json({
        "success": True,
        "path": target,
        "count": len(entries),
        "truncated": truncated,
        "entries": entries,
    }, indent=2)


@mcp.tool()
def moss_fs_stat(path: str) -> str:
    """Check one path on the MOSS host's local filesystem.

    Read-only. Returns exists, type (file/dir/symlink/other), size, mtime and
    symlink target. Cheap existence check before moss_fs_read/moss_fs_write.
    """
    try:
        target = _fs_path(path)
    except ValueError as exc:
        return _json({"success": False, "error": str(exc)})
    return _json({"success": True, **_fs_entry(target)}, indent=2)


@mcp.tool()
def moss_fs_read(path: str, offset: int = 1, limit: int = 2000) -> str:
    """Read a text file on the MOSS host's local filesystem.

    Read-only. 1-indexed line window (offset/limit), hard cap 2MB per call.
    Returns {content, totalLines, returnedLines, truncated} - page through
    with offset for big files.
    """
    try:
        target = _fs_path(path)
        if not os.path.isfile(target):
            return _json({"success": False, "error": f"not a regular file: {target}"})
        size = os.path.getsize(target)
        if size > FS_READ_MAX_BYTES * 4:
            return _json({"success": False,
                          "error": f"file too large ({size} bytes); use moss_fs_list/share_local_file or read in range chunks"})
        with open(target, "r", errors="replace") as handle:
            lines = handle.readlines()
        start = max(1, int(offset))
        end = min(len(lines), start - 1 + max(1, min(int(limit), 5000)))
        window = lines[start - 1:end]
        content = "".join(window)
        if len(content.encode("utf-8", errors="replace")) > FS_READ_MAX_BYTES:
            content = content.encode("utf-8", errors="replace")[:FS_READ_MAX_BYTES].decode("utf-8", errors="ignore")
            end = start - 1 + len(content.splitlines())
        return _json({
            "success": True,
            "path": target,
            "totalLines": len(lines),
            "offset": start,
            "returnedLines": len(window),
            "truncated": end < len(lines),
            "content": content,
        }, indent=2)
    except (OSError, ValueError) as exc:
        return _json({"success": False, "error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def moss_fs_write(path: str, content: str, append: bool = False) -> str:
    """Write text content to a file on the MOSS host's local filesystem.

    Creates parent directories automatically. append=true adds to the end
    instead of overwriting. Cap 16MB per call. Returns bytes written.
    """
    if (err := _require_write_scope()) is not None:
        return err
    try:
        target = _fs_path(path)
        payload = content.encode("utf-8")
        if len(payload) > FS_WRITE_MAX_BYTES:
            return _json({"success": False,
                          "error": f"content too large ({len(payload)} bytes > {FS_WRITE_MAX_BYTES})"})
        os.makedirs(os.path.dirname(target) or "/", exist_ok=True)
        mode = "a" if append else "w"
        with open(target, mode) as handle:
            handle.write(content)
        return _json({"success": True, "path": target, "bytesWritten": len(payload), "append": append})
    except (OSError, ValueError) as exc:
        return _json({"success": False, "error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def moss_fs_mkdir(path: str) -> str:
    """Create a directory (and parents) on the MOSS host's local filesystem."""
    if (err := _require_write_scope()) is not None:
        return err
    try:
        target = _fs_path(path)
        already_existed = os.path.isdir(target)
        os.makedirs(target, exist_ok=True)
        return _json({"success": True, "path": target, "alreadyExisted": already_existed})
    except (OSError, ValueError) as exc:
        return _json({"success": False, "error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def moss_fs_move(src: str, dst: str) -> str:
    """Move or rename a file/directory on the MOSS host's local filesystem.

    Falls back to copy+delete across filesystems (shutil semantics).
    """
    if (err := _require_write_scope()) is not None:
        return err
    try:
        source = _fs_path(src)
        dest = _fs_path(dst)
        if not os.path.exists(source) and not os.path.islink(source):
            return _json({"success": False, "error": f"source not found: {source}"})
        if os.path.isdir(dest) and not os.path.islink(dest):
            dest = os.path.join(dest, os.path.basename(source.rstrip("/")))
        os.makedirs(os.path.dirname(dest) or "/", exist_ok=True)
        shutil.move(source, dest)
        return _json({"success": True, "src": source, "dst": dest})
    except (OSError, ValueError, shutil.Error) as exc:
        return _json({"success": False, "error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def moss_fs_delete(path: str) -> str:
    """Delete a file/directory from the MOSS host's local filesystem (trashed).

    The path is MOVED into ~/.moss/fs_trash/<timestamp>_<name>, never
    unlinked, so deletion is recoverable. Directories move whole (no recurse
    into contents). Returns the trash location for restoring with moss_fs_move.
    """
    if (err := _require_write_scope()) is not None:
        return err
    try:
        target = _fs_path(path)
        if target == "/":
            return _json({"success": False, "error": "refusing to delete /"})
        if not os.path.exists(target) and not os.path.islink(target):
            return _json({"success": False, "error": f"not found: {target}"})
        os.makedirs(FS_TRASH_DIR, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        trash_path = os.path.join(FS_TRASH_DIR, f"{stamp}_{os.path.basename(target.rstrip('/')) or 'root-ish'}")
        shutil.move(target, trash_path)
        return _json({"success": True, "trashedFrom": target, "trashPath": trash_path,
                      "restoreHint": f"moss_fs_move(src={trash_path!r}, dst={target!r})"})
    except (OSError, ValueError, shutil.Error) as exc:
        return _json({"success": False, "error": f"{type(exc).__name__}: {exc}"})


# ── Host control (tmux + command execution) ──────────────────────────────

@mcp.tool()
def moss_tmux_new(name: str, work_dir: str = "", command: str = "") -> str:
    """Create a detached tmux session on the MOSS host, owned by the caller.

    Env is sanitized (no secret-bearing variables inherited) so credentials
    never land in the pane. An optional command is typed into the new session.

    Args:
        name: tmux session name, [A-Za-z0-9._-]{1,64}.
        work_dir: optional starting directory for the session.
        command: optional command to run immediately after creation.
    """
    if (err := _require_write_scope()) is not None:
        return err
    body = {"name": name, "workDir": work_dir, "command": command}
    return _json(_api("POST", "/api/host/tmux", body), indent=2)


@mcp.tool()
def moss_tmux_send(name: str, keys: str, enter: bool = True) -> str:
    """Send a literal command/keystrokes to a tmux session the caller owns.

    The text is sent verbatim (not interpreted as tmux key names); when
    ``enter`` is true an Enter is sent after it so a typed command runs.

    Args:
        name: target tmux session name (must be owned by the caller).
        keys: literal text to type into the pane.
        enter: send Enter after the text (default true).
    """
    if (err := _require_write_scope()) is not None:
        return err
    body = {"keys": keys, "enter": bool(enter)}
    return _json(_api("POST", f"/api/host/tmux/{_quote(name)}/send", body), indent=2)


@mcp.tool()
def moss_tmux_capture(name: str, lines: int = 200) -> str:
    """Capture the visible scrollback of a tmux session the caller owns.

    Output is secret-redacted and truncated. Use after moss_tmux_send to read
    a command's result.

    Args:
        name: target tmux session name (must be owned by the caller).
        lines: how many lines of scrollback to capture (1-2000).
    """
    n = max(1, min(2000, int(lines)))
    return _json(_api("GET", f"/api/host/tmux/{_quote(name)}/capture?lines={n}"), indent=2)


@mcp.tool()
def moss_exec(command: str, work_dir: str = "", timeout: float = 30) -> str:
    """Run a shell command on the MOSS host with a timeout + output truncation.

    Runs via ``bash -lc`` with a sanitized environment (no secret-bearing
    variables); stdout/stderr are secret-redacted and truncated before return.

    Args:
        command: shell command to execute.
        work_dir: optional working directory.
        timeout: seconds before the command is killed (1-300, default 30).
    """
    if (err := _require_write_scope()) is not None:
        return err
    body = {"command": command, "workDir": work_dir, "timeout": timeout}
    return _json(_api("POST", "/api/host/exec", body), indent=2)


@mcp.tool()
def moss_delegate(
    parent_session_id: str,
    target_harness: str,
    task_prompt: str,
    parent_harness: str = "",
    target_session_id: str = "",
    context_mode: str = "git_diff",
    auto_report_back: bool = True,
    cwd: str = "",
) -> str:
    """Delegate a subtask from one harness session to another (e.g. agy -> codex)."""
    if (err := _require_write_scope()) is not None:
        return err
    body = {
        "parentSessionId": parent_session_id,
        "parentHarness": _normalize_harness(parent_harness) if parent_harness else "",
        "targetHarness": _normalize_harness(target_harness),
        "taskPrompt": task_prompt,
        "targetSessionId": target_session_id,
        "contextMode": context_mode,
        "autoReportBack": bool(auto_report_back),
        "cwd": cwd,
    }
    return _json(_api("POST", "/api/orchestrator/delegate", body), indent=2)


@mcp.tool()
def moss_supervise(
    builder_session_id: str,
    builder_harness: str,
    reviewer_harness: str = "codex",
    reviewer_session_id: str = "",
    mode: str = "confirm",
    max_rounds: int = 3,
    require_diff: bool = True,
    instructions: str = "",
    name: str = "",
) -> str:
    """Attach a reviewer harness to supervise an existing builder session."""
    if (err := _require_write_scope()) is not None:
        return err
    body = {
        "builderSessionId": builder_session_id,
        "builderHarness": _normalize_harness(builder_harness),
        "reviewerHarness": _normalize_harness(reviewer_harness),
        "reviewerSessionId": reviewer_session_id,
        "mode": mode,
        "maxRounds": int(max_rounds),
        "requireDiff": bool(require_diff),
        "instructions": instructions,
        "name": name,
    }
    return _json(_api("POST", "/api/orchestrator/loops", body), indent=2)


# ── Entry point ─────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run(transport="stdio")
