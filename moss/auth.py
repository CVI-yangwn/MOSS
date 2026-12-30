"""Lightweight logical-user auth for MOSS.

This is a product-level view separator, not an OS security boundary. On these
dev boxes everyone is root, so users can bypass it outside MOSS.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import time
from dataclasses import dataclass

from fastapi import Request
from fastapi.responses import JSONResponse


COOKIE_NAME = "moss_auth"
AUTH_DIR = os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))
SECRET_FILE = os.path.join(AUTH_DIR, "auth_secret")
COOKIE_MAX_AGE = 60 * 60 * 24 * 30
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")


def host_os_username() -> str:
    """Resolve the local OS username running MOSS instead of a hardcoded user."""
    candidates: list[str] = []
    try:
        candidates.append(pwd.getpwuid(os.getuid()).pw_name)
    except Exception:
        pass
    candidates.extend([
        os.environ.get("USER", ""),
        os.environ.get("LOGNAME", ""),
    ])
    for candidate in candidates:
        cleaned = str(candidate or "").strip()
        if cleaned and _USERNAME_RE.match(cleaned):
            return cleaned
    return "shared"


def default_username() -> str:
    """Return explicit MOSS_DEFAULT_USER if configured, otherwise the host OS user."""
    explicit = os.environ.get("MOSS_DEFAULT_USER", "").strip()
    if explicit and _USERNAME_RE.match(explicit):
        return explicit
    return host_os_username()


@dataclass(frozen=True)
class CurrentUser:
    user_id: str
    username: str
    authenticated: bool = False
    role: str = "user"

    @property
    def is_admin(self) -> bool:
        # Grant admin rights to the host OS owner, configured default owner
        # (when non-shared), and any explicit MOSS_ADMIN_USERS overrides.
        admins: set[str] = set()
        for candidate in (host_os_username(), default_username()):
            if candidate and candidate != "shared":
                admins.add(candidate)
                admins.add(f"user:{candidate.lower()}")
        for raw in os.environ.get("MOSS_ADMIN_USERS", "").split(","):
            entry = raw.strip()
            if entry:
                admins.add(entry)
                if not entry.startswith("user:"):
                    admins.add(f"user:{entry.lower()}")
        return self.role == "admin" or self.username in admins or self.user_id in admins

    def public(self) -> dict:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "authenticated": self.authenticated,
            "role": "admin" if self.is_admin else self.role,
        }


def _secret() -> bytes:
    os.makedirs(AUTH_DIR, exist_ok=True)
    if os.path.isfile(SECRET_FILE):
        with open(SECRET_FILE, "rb") as f:
            data = f.read().strip()
            if data:
                return data
    data = secrets.token_hex(32).encode()
    with open(SECRET_FILE, "wb") as f:
        f.write(data)
    os.chmod(SECRET_FILE, 0o600)
    return data


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def _sign(payload_b64: str) -> str:
    return hmac.new(_secret(), payload_b64.encode(), hashlib.sha256).hexdigest()


def make_cookie(user: CurrentUser) -> str:
    payload = {
        "user_id": user.user_id,
        "username": user.username,
        "role": user.role,
        "iat": int(time.time()),
    }
    payload_b64 = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{payload_b64}.{_sign(payload_b64)}"


def parse_cookie(value: str | None) -> CurrentUser | None:
    if not value or "." not in value:
        return None
    payload_b64, sig = value.rsplit(".", 1)
    if not hmac.compare_digest(_sign(payload_b64), sig):
        return None
    try:
        payload = json.loads(_unb64(payload_b64).decode())
    except Exception:
        return None
    user_id = str(payload.get("user_id", "")).strip()
    username = str(payload.get("username", "")).strip()
    if not user_id or not username:
        return None
    return CurrentUser(
        user_id=user_id,
        username=username,
        authenticated=True,
        role=str(payload.get("role") or "user"),
    )


def current_user(request: Request) -> CurrentUser:
    signed_user = fleet_user(request)
    if signed_user:
        return signed_user
    user = parse_cookie(request.cookies.get(COOKIE_NAME))
    if user:
        return user
    header_uid = request.headers.get("X-MOSS-User-Id", "").strip()
    header_name = request.headers.get("X-MOSS-Username", "").strip()
    client = getattr(request, "client", None)
    client_host = getattr(client, "host", "") if client else ""
    is_remote = bool(client_host and client_host not in ("127.0.0.1", "::1", "testclient", "localhost"))
    has_bad_fleet_sig = bool(request.headers.get("X-MOSS-Fleet-Signature"))
    allow_unsigned_headers = (
        not has_bad_fleet_sig
        and (not is_remote or not _cluster_secret() or os.environ.get("MOSS_TRUST_USER_HEADERS") == "1")
    )
    if header_uid and header_name and allow_unsigned_headers:
        return CurrentUser(user_id=header_uid, username=header_name, authenticated=True)
    fallback = default_username()
    return CurrentUser(user_id=f"user:{fallback.lower()}", username=fallback, authenticated=False)


def _cluster_secret() -> str:
    return os.environ.get("MOSS_CLUSTER_SECRET", "").strip()


def _fleet_payload(user: CurrentUser, method: str, path: str, ts: str) -> str:
    return "\n".join([user.user_id, user.username, user.role, method.upper(), path, ts])


def fleet_signature_headers(user: CurrentUser, method: str, path: str) -> dict[str, str]:
    """Headers used by a controller when proxying requests to workers."""
    ts = str(int(time.time()))
    headers = {
        "X-MOSS-User-Id": user.user_id,
        "X-MOSS-Username": user.username,
        "X-MOSS-User-Role": user.role,
        "X-MOSS-Fleet-Ts": ts,
    }
    secret = _cluster_secret()
    if secret:
        payload = _fleet_payload(user, method, path, ts)
        headers["X-MOSS-Fleet-Signature"] = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return headers


def fleet_user(request: Request) -> CurrentUser | None:
    """Return a proxied fleet user only when the request has a valid signature."""
    secret = _cluster_secret()
    if not secret:
        return None
    user_id = request.headers.get("X-MOSS-User-Id", "").strip()
    username = request.headers.get("X-MOSS-Username", "").strip()
    role = request.headers.get("X-MOSS-User-Role", "user").strip() or "user"
    ts = request.headers.get("X-MOSS-Fleet-Ts", "").strip()
    sig = request.headers.get("X-MOSS-Fleet-Signature", "").strip()
    if not user_id or not username or not ts or not sig:
        return None
    try:
        age = abs(time.time() - int(ts))
    except ValueError:
        return None
    if age > 300:
        return None
    user = CurrentUser(user_id=user_id, username=username, authenticated=True, role=role)
    expected = hmac.new(
        secret.encode(),
        _fleet_payload(user, request.method, request.url.path, ts).encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return None
    return user


def user_from_login(username: str = "", sk: str = "") -> CurrentUser:
    username = username.strip()
    sk = sk.strip()
    if username:
        if not _USERNAME_RE.match(username):
            raise ValueError("username may only contain letters, digits, _, -, ., @")
        user_id = "user:" + username.lower()
        return CurrentUser(user_id=user_id, username=username, authenticated=True)
    if sk:
        digest = hashlib.sha256(sk.encode()).hexdigest()
        suffix = sk[-6:] if len(sk) >= 6 else digest[:6]
        return CurrentUser(user_id="sk:" + digest[:16], username="sk-..." + suffix, authenticated=True)
    raise ValueError("username or sk is required")


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def set_auth_cookie(resp: JSONResponse, user: CurrentUser, request: Request | None = None) -> None:
    secure = _truthy(os.environ.get("MOSS_COOKIE_SECURE"))
    if request is not None and request.url.scheme == "https":
        secure = True
    resp.set_cookie(
        COOKIE_NAME,
        make_cookie(user),
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="none" if secure else "lax",
        secure=secure,
        path="/",
    )


def clear_auth_cookie(resp: JSONResponse) -> None:
    resp.delete_cookie(COOKIE_NAME)
