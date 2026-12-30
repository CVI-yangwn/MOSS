"""Access gate: every non-local request must present the access token.

MOSS drives live terminals, so reaching the port used to mean full control. The
per-user cookie in ``auth.py`` only separates views (it needs no secret). This
gate sits in front of everything else:

* a request from the machine itself (no proxy headers) passes, so hooks and CLI
  helpers that call ``127.0.0.1`` keep working;
* a signed fleet request passes (it is verified against the cluster secret);
* ``/mcp`` passes, it has its own bearer token;
* anything else needs the token, as the ``moss_access`` cookie (set by the login
  page or a one-time ``?token=`` link), ``Authorization: Bearer`` or
  ``X-MOSS-Token``.

The token lives in ``$MOSS_ACCESS_TOKEN`` or ``$MOSS_HOME/access_token`` (created
on first start, mode 0600). ``MOSS_ACCESS_GATE=off`` turns the gate off.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import os
import secrets
import time
from urllib.parse import parse_qs, quote, urlencode

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .auth import fleet_user

COOKIE = "moss_access"
COOKIE_MAX_AGE = 60 * 60 * 24 * 30
TOKEN_FILE = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "access_token")
_PROXY_HEADERS = (b"x-forwarded-for", b"forwarded", b"x-real-ip")
_MAX_FAILURES, _FAILURE_WINDOW = 10, 300
_failures: dict[str, list[float]] = {}


def enabled() -> bool:
    return os.environ.get("MOSS_ACCESS_GATE", "on").strip().lower() not in {"off", "0", "false", "no"}


def load_token() -> str:
    token = os.environ.get("MOSS_ACCESS_TOKEN", "").strip()
    if token:
        return token
    try:
        with open(TOKEN_FILE) as f:
            token = f.read().strip()
    except OSError:
        token = ""
    if token:
        return token
    token = secrets.token_urlsafe(24)
    os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    return token


def _cookie_value(token: str) -> str:
    # The cookie proves knowledge of the token without carrying it.
    return hmac.new(token.encode(), b"moss-access-cookie", hashlib.sha256).hexdigest()


def _same(a: str, b: str) -> bool:
    return bool(a) and hmac.compare_digest(a.encode(), b.encode())


def _headers(scope: Scope) -> dict[bytes, bytes]:
    return {k.lower(): v for k, v in scope.get("headers") or []}


def _client_ip(scope: Scope) -> str:
    client = scope.get("client")
    return client[0] if client else ""


def _is_local(scope: Scope, headers: dict[bytes, bytes]) -> bool:
    if any(h in headers for h in _PROXY_HEADERS):
        return False  # a reverse proxy on this host would make everyone look local
    try:
        return ipaddress.ip_address(_client_ip(scope)).is_loopback
    except ValueError:
        return False


def _cookies(headers: dict[bytes, bytes]) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in headers.get(b"cookie", b"").decode("latin-1").split(";"):
        name, _, value = part.strip().partition("=")
        if name:
            out[name] = value
    return out


def _presented_ok(scope: Scope, headers: dict[bytes, bytes], token: str) -> bool:
    if _same(_cookies(headers).get(COOKIE, ""), _cookie_value(token)):
        return True
    auth = headers.get(b"authorization", b"").decode("latin-1")
    if auth.lower().startswith("bearer ") and _same(auth[7:].strip(), token):
        return True
    return _same(headers.get(b"x-moss-token", b"").decode("latin-1").strip(), token)


def _rate_limited(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _failures.get(ip, []) if now - t < _FAILURE_WINDOW]
    _failures[ip] = recent
    if len(_failures) > 2000:
        _failures.clear()
    return len(recent) >= _MAX_FAILURES


def _note_failure(ip: str) -> None:
    _failures.setdefault(ip, []).append(time.time())


def _safe_next(value: str) -> str:
    # Only same-site paths: never an absolute URL or a protocol-relative one.
    return value if value.startswith("/") and not value.startswith("//") and "\\" not in value else "/"


def _origin_allowed(headers: dict[bytes, bytes]) -> bool:
    """Reject cross-origin browser requests/WebSockets (blocks CSWSH & localhost CSRF)."""
    raw_origin = headers.get(b"origin", b"").decode("latin-1").strip()
    if not raw_origin:
        return True
    allowed_extra = {
        o.strip().rstrip("/").lower()
        for o in os.environ.get("MOSS_ALLOWED_ORIGINS", "").split(",")
        if o.strip()
    }
    if raw_origin.rstrip("/").lower() in allowed_extra:
        return True
    from urllib.parse import urlsplit
    origin_host = urlsplit(raw_origin).netloc.lower()
    req_host = headers.get(b"host", b"").decode("latin-1").strip().lower()
    if not origin_host or not req_host:
        return False
    return origin_host == req_host


def _login_page(next_path: str, error: str = "") -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    body = f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>MOSS Login</title>
<style>body{{font:15px system-ui,sans-serif;background:#faf9f5;color:#1f1e1d;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
form{{background:#fff;border:1px solid #e4e1d8;border-radius:14px;padding:28px;width:min(360px,90vw);box-shadow:0 6px 24px rgba(0,0,0,.06)}}
h1{{font-size:18px;margin:0 0 6px}}p{{color:#6b6860;margin:0 0 16px;font-size:13px}}
.hint{{font-size:12px;color:#8a857c;margin-top:12px}}code{{background:#f3f1ea;padding:2px 5px;border-radius:4px}}
input{{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #cfcbbf;border-radius:9px;font-size:15px}}
button{{margin-top:12px;width:100%;padding:10px;border:0;border-radius:9px;background:#c4623f;color:#fff;font-size:15px;cursor:pointer}}
.err{{color:#b3261e}}</style></head><body>
<form method="post" action="/__moss_login"><h1>MOSS</h1><p>Enter access token / 请输入访问令牌</p>{err}
<input type="hidden" name="next" value="{html.escape(next_path, quote=True)}">
<input name="token" type="password" autocomplete="current-password" autofocus placeholder="Access token / 访问令牌">
<button type="submit">Continue / 进入</button>
<p class="hint">Token file: <code>~/.moss/access_token</code></p></form></body></html>"""
    return HTMLResponse(body, status_code=401 if error else 200, headers={"Cache-Control": "no-store"})


def _set_cookie(resp: Response, token: str, secure: bool) -> None:
    resp.set_cookie(COOKIE, _cookie_value(token), max_age=COOKIE_MAX_AGE, httponly=True,
                    samesite="lax", secure=secure, path="/")


class AccessGate:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = _headers(scope)
        # Always enforce same-origin on WebSocket upgrades and cross-origin mutating HTTP
        # requests (prevents CSWSH / localhost CSRF even when AccessGate token is disabled).
        if not _origin_allowed(headers):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            method = str(scope.get("method") or "GET").upper()
            if method not in ("GET", "HEAD", "OPTIONS"):
                resp = JSONResponse({"error": "cross-origin request blocked"}, status_code=403)
                await resp(scope, receive, send)
                return
        if not enabled():
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        token = load_token()
        if (_is_local(scope, headers) or path == "/mcp" or path.startswith("/mcp/")
                or _presented_ok(scope, headers, token)
                or (scope["type"] == "http" and b"x-moss-fleet-signature" in headers
                    and fleet_user(Request(scope)) is not None)):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        resp = await self._challenge(scope, receive, headers, path, token)
        await resp(scope, receive, send)

    async def _challenge(self, scope: Scope, receive: Receive, headers: dict[bytes, bytes],
                         path: str, token: str) -> Response:
        ip = _client_ip(scope)
        fwd_proto = headers.get(b"x-forwarded-proto", b"").decode("latin-1").split(",")[0].strip().lower()
        secure = scope.get("scheme") == "https" or fwd_proto == "https" or os.environ.get("MOSS_COOKIE_SECURE") == "1"
        method = scope.get("method", "GET")
        if path == "/__moss_login" and method == "POST":
            form = parse_qs((await Request(scope, receive).body()).decode("utf-8", "replace"))
            nxt = _safe_next((form.get("next") or ["/"])[0])
            if _rate_limited(ip):
                return JSONResponse({"error": "too many attempts"}, status_code=429)
            if _same((form.get("token") or [""])[0].strip(), token):
                resp = RedirectResponse(nxt, status_code=303)
                _set_cookie(resp, token, secure)
                return resp
            _note_failure(ip)
            return _login_page(nxt, "令牌不对")
        query = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
        if method == "GET" and "token" in query:
            if _rate_limited(ip):
                return JSONResponse({"error": "too many attempts"}, status_code=429)
            if _same(query["token"][0].strip(), token):
                rest = urlencode([(k, v) for k, vs in query.items() if k != "token" for v in vs])
                resp = RedirectResponse(path + ("?" + rest if rest else ""), status_code=303)
                _set_cookie(resp, token, secure)
                return resp
            _note_failure(ip)
        wants_html = method == "GET" and b"text/html" in headers.get(b"accept", b"")
        if wants_html:
            qs = scope.get("query_string", b"").decode("latin-1")
            return _login_page(_safe_next(path + ("?" + qs if qs else "")))
        return JSONResponse({"error": "authentication required"}, status_code=401,
                            headers={"WWW-Authenticate": 'Bearer realm="moss"'})
