"""Streamable-HTTP transport for the MOSS MCP server.

The stdio transport (``mcp_server.py``) is spawned by a local harness and acts
as whoever owns the process. This module exposes the same tools over HTTP so an
agent on another machine can drive MOSS sessions, which means identity can no
longer come from the environment - it has to come from the request.

Auth is a static long-lived bearer token per logical owner, minted and shown in
the "connect MCP" panel (``/api/mcp/...``). That is deliberately not the SDK's
``token_verifier`` path: that path demands a full OAuth ``AuthSettings`` (issuer
URL, protected-resource metadata, discovery routes), which is more surface than
a personal token needs and makes clients probe endpoints we do not implement.
The middleware below authenticates, answers 401 with a ``WWW-Authenticate``
challenge when it must, and pins the resolved owner into ``REQUEST_OWNER``
before the transport's task groups spawn, so every tool calls MOSS's REST API as
that owner.

Two deliberate choices, both learned the hard way:

* The routes are registered on the app's own router instead of being ``Mount``-ed
  at ``/mcp``. Mounting rewrites the path, so the SDK's inner route ends up at
  ``/mcp/mcp`` and clients hitting ``/mcp`` get a 307 to ``/mcp/`` first.
* ``json_response=True``. The default SSE response would flow through the app's
  existing ``GZipMiddleware``, and buffered SSE is a reliable way to make an MCP
  client hang. Our tools are plain request/response, so JSON is enough.
"""

from __future__ import annotations

import json

from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.transport_security import TransportSecuritySettings

from . import mcp_auth
from .mcp_auth import MCP_PATH
from .mcp_server import REQUEST_OWNER, mcp

_BEARER = "bearer "


def bearer_token(scope: Scope) -> str:
    """Pull the bearer token out of an ASGI scope, or return ""."""
    for key, value in scope.get("headers") or []:
        if key == b"authorization":
            raw = value.decode("latin-1").strip()
            if raw.lower().startswith(_BEARER):
                return raw[len(_BEARER):].strip()
    return ""


def client_ip(scope: Scope) -> str:
    client = scope.get("client")
    return str(client[0]) if client else ""


def owner_context(record: dict) -> dict:
    return {
        "user_id": str(record.get("user_id") or ""),
        "username": str(record.get("username") or ""),
        "scope": str(record.get("scope") or mcp_auth.DEFAULT_SCOPE),
    }


def _handles_mcp_path(path: str) -> bool:
    return path == MCP_PATH or path.startswith(MCP_PATH + "/")


def _unauthorized(reason: str) -> bytes:
    return json.dumps({
        "jsonrpc": "2.0",
        "error": {
            "code": -32001,
            "message": f"Unauthorized: {reason}",
            "data": {
                "hint": 'Send "Authorization: Bearer moss-mcp-..." - the token is in '
                        "MOSS -> Connect MCP.",
            },
        },
        "id": None,
    }).encode()


class BearerAuthMiddleware:
    """Require a valid owner token on the MCP endpoint, and pin that owner.

    Mounted app-wide but a no-op outside ``/mcp``, so MOSS's cookie-based API
    auth and the static file routes keep working untouched.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or not _handles_mcp_path(scope.get("path") or ""):
            await self.app(scope, receive, send)
            return

        raw = bearer_token(scope)
        if not raw:
            await self._reject(scope, receive, send, "missing bearer token")
            return

        record = mcp_auth.verify_token(raw)
        if not record:
            await self._reject(scope, receive, send, "unknown or revoked token")
            return

        owner = owner_context(record)
        if not owner["username"]:
            await self._reject(scope, receive, send, "token has no owner")
            return

        REQUEST_OWNER.set(owner)
        mcp_auth.touch(record, client_ip(scope))
        await self.app(scope, receive, send)

    async def _reject(self, scope: Scope, receive: Receive, send: Send, reason: str) -> None:
        body = _unauthorized(reason)
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b'Bearer realm="moss"'),
            ],
        })
        await send({"type": "http.response.body", "body": body})


def mcp_asgi_app():
    """Build the streamable HTTP MCP app (not mounted - see module docstring)."""
    # The SDK turns DNS-rebinding protection on by default and, because its own
    # `host` defaults to 127.0.0.1, only whitelists 127.0.0.1:*/localhost:*.
    # Serving on 0.0.0.0 means every real client (10.x hostname or IP) would get
    # 421 Invalid Host. That protection exists to stop a browser on this machine
    # from being tricked into talking to a localhost-bound server; this endpoint
    # is deliberately reachable from other machines and every request must carry
    # an owner token, so host pinning buys nothing here.
    return mcp.streamable_http_app(
        streamable_http_path=MCP_PATH,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


def install_mcp(app) -> object:
    """Register the MCP endpoint on a Starlette/FastAPI app.

    Returns the MCP app whose lifespan the caller must enter, e.g.::

        mcp_app = install_mcp(app)

        @asynccontextmanager
        async def lifespan(app):
            async with mcp_app.router.lifespan_context(mcp_app):
                yield

    Starlette never runs a sub-app's lifespan, and the streamable session manager
    is started there - skip it and every request fails at runtime.
    """
    from contextlib import asynccontextmanager

    inner = mcp_asgi_app()
    for route in inner.routes:
        app.router.routes.append(route)

    @asynccontextmanager
    async def combined_lifespan(_app):
        async with inner.router.lifespan_context(inner):
            yield

    # The application already enters the returned router's lifespan.
    class Transports:
        class router:
            lifespan_context = staticmethod(combined_lifespan)
    return Transports()
