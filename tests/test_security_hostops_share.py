"""Security regression tests: host-ops default-deny gate + share escalation.

Covers the follow-up hardening:
  * host_ops is OFF by default (``MOSS_ENABLE_HOST_OPS`` unset) and, when on,
    only the operator (``user:shared``) or an allowlisted user may drive it.
  * env sanitation keeps session-plumbing vars (SSH_AUTH_SOCK/DBus) but drops
    real secret-named vars, and ``moss-mcp-…`` tokens are redacted from output.
  * agent-session share mutation requires *write* access, so a read-shared
    collaborator can no longer escalate their own or anyone else's role.
"""

import pytest

from moss import ownership
from moss.auth import CurrentUser
from moss.services import agent_sessions, host_ops


OPERATOR = CurrentUser(user_id="user:shared", username="shared", authenticated=True, role="user")
WRITER = CurrentUser(user_id="user:writer", username="writer", authenticated=True, role="user")
ALLOWED = CurrentUser(user_id="user:allowed", username="allowed", authenticated=True, role="user")

SID = "sec-share-session"


# ── Gate: default-off ────────────────────────────────────────────────────────

def test_host_ops_disabled_by_default(monkeypatch):
    """Even the operator is denied until MOSS_ENABLE_HOST_OPS is set."""
    monkeypatch.delenv("MOSS_ENABLE_HOST_OPS", raising=False)
    for user in (OPERATOR, WRITER):
        r = host_ops.host_exec(user, "echo hi")
        assert r["success"] is False
        assert r["error"] == "Forbidden"
        assert "exitCode" not in r  # command never ran


def test_non_operator_denied_on_every_primitive(monkeypatch):
    """With host-ops enabled, a non-operator non-allowlisted user is still 403
    on all four primitives — and the gate fires before any tmux/shell runs."""
    monkeypatch.setenv("MOSS_ENABLE_HOST_OPS", "1")
    monkeypatch.delenv("MOSS_HOST_OPS_ALLOWLIST", raising=False)
    calls = [
        (host_ops.host_exec, (WRITER, "echo hi")),
        (host_ops.host_tmux_new, (WRITER, "ducc-sec-nope")),
        (host_ops.host_tmux_send, (WRITER, "ducc-sec-nope", "echo hi")),
        (host_ops.host_tmux_capture, (WRITER, "ducc-sec-nope")),
    ]
    for fn, args in calls:
        r = fn(*args)
        assert r["success"] is False, (fn.__name__, r)
        assert r["error"] == "Forbidden", (fn.__name__, r)


def test_secret_read_is_gated(monkeypatch):
    """A non-operator cannot `cat` host files — the gate blocks exec entirely,
    so on-disk secrets are protected by authz, not by output redaction."""
    monkeypatch.setenv("MOSS_ENABLE_HOST_OPS", "1")
    monkeypatch.delenv("MOSS_HOST_OPS_ALLOWLIST", raising=False)
    r = host_ops.host_exec(WRITER, "cat /etc/hostname")
    assert r["success"] is False
    assert r["error"] == "Forbidden"
    assert "exitCode" not in r  # never executed


# ── Gate: who may pass ───────────────────────────────────────────────────────

def test_operator_can_exec_when_enabled(monkeypatch):
    monkeypatch.setenv("MOSS_ENABLE_HOST_OPS", "1")
    monkeypatch.delenv("MOSS_HOST_OPS_ALLOWLIST", raising=False)
    r = host_ops.host_exec(OPERATOR, "echo hi")
    assert r["success"] is True
    assert r["exitCode"] == 0
    assert "hi" in r["stdout"]


def test_allowlist_permits_by_id_and_username(monkeypatch):
    monkeypatch.setenv("MOSS_ENABLE_HOST_OPS", "1")
    monkeypatch.setenv("MOSS_HOST_OPS_ALLOWLIST", "user:allowed, somebodyelse")
    nobody = CurrentUser("user:nobody", "nobody", True)
    assert host_ops._host_ops_permitted(ALLOWED) is True     # matched by user_id
    assert host_ops._host_ops_permitted(OPERATOR) is True    # operator always
    assert host_ops._host_ops_permitted(nobody) is False
    # Username membership also counts.
    monkeypatch.setenv("MOSS_HOST_OPS_ALLOWLIST", "nobody")
    assert host_ops._host_ops_permitted(nobody) is True
    # End-to-end: an allowlisted non-operator can actually exec.
    monkeypatch.setenv("MOSS_HOST_OPS_ALLOWLIST", "user:allowed")
    r = host_ops.host_exec(ALLOWED, "echo hi")
    assert r["success"] is True
    assert "hi" in r["stdout"]


# ── Env sanitation + redaction ───────────────────────────────────────────────

def test_env_sanitize_keeps_plumbing_drops_secrets(monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-abc/agent.123")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/0/bus")
    monkeypatch.setenv("API_KEY", "sk-abcdef1234567890")
    monkeypatch.setenv("AUTH_TOKEN", "tok-abcdef123456")
    monkeypatch.setenv("SECRET_X", "hunter2hunter2")
    env = host_ops._safe_subprocess_env()
    assert "SSH_AUTH_SOCK" in env           # false-positive from the old bare AUTH
    assert "DBUS_SESSION_BUS_ADDRESS" in env
    assert "API_KEY" not in env
    assert "AUTH_TOKEN" not in env
    assert "SECRET_X" not in env
    assert host_ops._is_secret_env_name("SSH_AUTH_SOCK") is False
    assert host_ops._is_secret_env_name("AUTH_TOKEN") is True


def test_redacts_moss_mcp_token():
    token = "moss-mcp-" + "a" * 40
    out = host_ops._redact_secrets("x " + token + " y")
    assert token not in out
    assert host_ops.REDACTION in out


# ── Share escalation ─────────────────────────────────────────────────────────

def test_read_shared_user_cannot_escalate_share(monkeypatch, tmp_path):
    """Session owned by Alice; Bob is granted READ only. Bob must not be able
    to add a write share or promote an existing share — only write/owner can."""
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(agent_sessions, "grant_session_share", ownership.grant_session_share)
    monkeypatch.setattr(agent_sessions, "update_session_share", ownership.update_session_share)
    monkeypatch.setattr(agent_sessions, "list_session_shares", ownership.list_session_shares)
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})

    alice = CurrentUser("user:alice", "alice", True)
    bob = CurrentUser("user:bob", "bob", True)
    session = {"sessionId": SID, "harness": "claude", "cwd": "/tmp", "ownerUserId": alice.user_id}
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_a, **_k: dict(session))
    ownership.set_session_owner(SID, alice)

    # Owner grants Bob read-only.
    granted = agent_sessions.share_agent_session(SID, alice, "bob", "read")
    assert granted["success"]

    # Bob (read-only) may NOT create a write share for anyone.
    denied_share = agent_sessions.share_agent_session(SID, bob, "carol", "write")
    assert denied_share == {"success": False, "error": "Forbidden"}

    # Bob may NOT promote his own grant to write.
    denied_update = agent_sessions.update_agent_session_share(SID, bob, "user:bob", "write")
    assert denied_update == {"success": False, "error": "Forbidden"}

    # The owner can still manage shares.
    promoted = agent_sessions.update_agent_session_share(SID, alice, "user:bob", "write")
    assert promoted["success"]
    assert promoted["grant"]["permission"] == "write"
