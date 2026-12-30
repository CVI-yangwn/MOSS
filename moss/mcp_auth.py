"""Per-owner bearer tokens for the remote MCP endpoint.

MOSS's HTTP API trusts the ``X-MOSS-User-Id`` / ``X-MOSS-Username`` headers,
which is fine for localhost callers but not for an MCP endpoint that other
machines connect to. This module mints one long-lived token per logical owner so
an external agent can authenticate as exactly one owner and see only that
owner's sessions.

Tokens are stored in plaintext in ``$MOSS_HOME/mcp_tokens.json`` (mode 0600).
They are re-displayable in the "connect MCP" panel on purpose - the UI has to
show the token again when the user comes back to copy it. This is the same trust
level as the SKs already sitting in ``api_key_helper.sh`` / ``providers.json``
next door, so hashing here would buy nothing except a broken copy button.
Verification still compares with :func:`secrets.compare_digest`.
"""

from __future__ import annotations

import json
import os
import secrets
import tempfile
import time

TOKEN_PREFIX = "moss-mcp-"
TOKEN_BYTES = 24
STORE_VERSION = 1

# Default scope for tokens minted before scopes existed, and for callers that
# don't pass one - keeps every pre-existing token (and its API callers) a
# no-op migration. "readonly" is the only other scope right now; enforcement
# lives in mcp_server.py / mcp_http.py, not here.
DEFAULT_SCOPE = "full"

# Public path of the streamable HTTP endpoint. Lives here, not in mcp_http.py,
# so the API module can advertise the endpoint without importing the MCP SDK -
# the SDK is an optional runtime dependency and must not be forced on every
# importer of moss.api.
MCP_PATH = "/mcp"

_LAST_USED_WRITE_INTERVAL = 60.0


def _home() -> str:
    return os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))


def store_path() -> str:
    return os.path.join(_home(), "mcp_tokens.json")


def _load() -> dict:
    path = store_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {"version": STORE_VERSION, "tokens": {}}
    except (json.JSONDecodeError, OSError):
        return {"version": STORE_VERSION, "tokens": {}}
    if not isinstance(data, dict):
        return {"version": STORE_VERSION, "tokens": {}}
    tokens = data.get("tokens")
    if not isinstance(tokens, dict):
        data["tokens"] = {}
    data.setdefault("version", STORE_VERSION)
    return data


def _save(data: dict) -> None:
    path = store_path()
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".mcp_tokens.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _key(user_id: str, username: str, label: str = "default") -> str:
    # "default" keeps the pre-scope key shape (username|user_id) so every
    # existing full-access token untouched by this change still resolves -
    # only a non-default label gets the extra segment.
    label = label or "default"
    if label == "default":
        return f"{username}|{user_id}"
    return f"{username}|{user_id}|{label}"


def _new_token() -> str:
    return TOKEN_PREFIX + secrets.token_hex(TOKEN_BYTES)


def mask(token: str) -> str:
    """``moss-mcp-1a2b...9f0e`` - enough to identify, not enough to use."""
    if not token:
        return ""
    if len(token) <= len(TOKEN_PREFIX) + 8:
        return token[: len(TOKEN_PREFIX)] + "…"
    return f"{token[: len(TOKEN_PREFIX) + 6]}…{token[-4:]}"


def _record(user_id: str, username: str, token: str, label: str, scope: str) -> dict:
    return {
        "token": token,
        "user_id": user_id,
        "username": username,
        "label": label or "default",
        "scope": scope or DEFAULT_SCOPE,
        "created_at": time.time(),
        "last_used_at": 0.0,
        "last_used_ip": "",
    }


def get_token(user_id: str, username: str, label: str = "default", scope: str = DEFAULT_SCOPE) -> dict:
    """Return this owner's token for (label, scope), minting one on first use.

    ``label="default"`` is the original single-token-per-owner slot (existing
    callers, existing tokens, untouched). A different label - e.g. "readonly"
    - gets its own key and its own token, so an owner can hold several tokens
    with different scopes side by side.
    """
    if not username:
        raise ValueError("username is required for an MCP token")
    data = _load()
    key = _key(user_id, username, label)
    record = data["tokens"].get(key)
    if isinstance(record, dict) and record.get("token"):
        # Keep identity fields honest if the caller's view of the owner changed.
        changed = False
        if record.get("user_id") != user_id or record.get("username") != username:
            record["user_id"] = user_id
            record["username"] = username
            changed = True
        if not record.get("scope"):
            record["scope"] = DEFAULT_SCOPE
            changed = True
        if changed:
            _save(data)
        return record
    record = _record(user_id, username, _new_token(), label, scope)
    data["tokens"][key] = record
    _save(data)
    return record


def rotate_token(user_id: str, username: str, label: str = "default", scope: str = "") -> dict:
    """Mint a fresh token for this owner+label, invalidating the previous one.

    ``scope`` defaults to the existing record's scope (or DEFAULT_SCOPE for a
    brand-new label) so rotating a readonly token can't accidentally upgrade
    it to full access.
    """
    if not username:
        raise ValueError("username is required for an MCP token")
    data = _load()
    key = _key(user_id, username, label)
    existing = data["tokens"].get(key)
    effective_scope = scope or (existing.get("scope") if isinstance(existing, dict) else "") or DEFAULT_SCOPE
    record = _record(user_id, username, _new_token(), label, effective_scope)
    data["tokens"][key] = record
    _save(data)
    return record


def revoke_token(user_id: str, username: str, label: str = "default") -> bool:
    data = _load()
    if data["tokens"].pop(_key(user_id, username, label), None) is None:
        return False
    _save(data)
    return True


def verify_token(token: str) -> dict | None:
    """Resolve a bearer token to its owner record, or ``None``."""
    token = (token or "").strip()
    if not token or not token.startswith(TOKEN_PREFIX):
        return None
    data = _load()
    for record in data["tokens"].values():
        if not isinstance(record, dict):
            continue
        stored = record.get("token") or ""
        if stored and secrets.compare_digest(stored, token):
            record.setdefault("scope", DEFAULT_SCOPE)
            return record
    return None


def touch(record: dict, ip: str = "") -> None:
    """Record last use, writing at most once a minute to avoid disk churn."""
    now = time.time()
    last = float(record.get("last_used_at") or 0.0)
    if now - last < _LAST_USED_WRITE_INTERVAL and record.get("last_used_ip") == ip:
        return
    data = _load()
    key = _key(record.get("user_id", ""), record.get("username", ""), record.get("label", "default"))
    stored = data["tokens"].get(key)
    if not isinstance(stored, dict) or stored.get("token") != record.get("token"):
        return
    stored["last_used_at"] = now
    stored["last_used_ip"] = ip
    _save(data)
    record["last_used_at"] = now
    record["last_used_ip"] = ip


def list_tokens() -> list[dict]:
    """All owner records, newest first, token included for local/admin display."""
    records = [r for r in _load()["tokens"].values() if isinstance(r, dict)]
    for r in records:
        r.setdefault("scope", DEFAULT_SCOPE)
    records.sort(key=lambda r: float(r.get("created_at") or 0.0), reverse=True)
    return records
