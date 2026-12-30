"""Tests for host control primitives (tmux + bounded exec)."""

import os
import time

import pytest

from moss import ownership
from moss.auth import CurrentUser
from moss.services import host_ops


USER = CurrentUser(user_id="user:tester", username="tester", authenticated=True, role="user")
OTHER = CurrentUser(user_id="user:other", username="other", authenticated=True, role="user")


@pytest.fixture(autouse=True)
def enable_host_ops(monkeypatch):
    """Host ops are default-deny now; these tests exercise the primitives'
    behaviour past the gate. Enable the surface and allowlist both test
    identities (neither is the operator ``user:shared``) so the existing
    ownership assertions below still reach the real tmux/exec logic. The gate
    itself is covered separately in tests/test_security_hostops_share.py."""
    monkeypatch.setenv("MOSS_ENABLE_HOST_OPS", "1")
    monkeypatch.setenv("MOSS_HOST_OPS_ALLOWLIST", "user:tester,user:other")
    yield


@pytest.fixture()
def owner_store(tmp_path, monkeypatch):
    """Isolate the owner registry to a temp file so tests don't touch prod."""
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    yield


@pytest.fixture()
def tmux_name(owner_store):
    name = f"ducc-test-{os.getpid()}-{int(time.time()*1000)%100000}"
    yield name
    import subprocess
    subprocess.run(["tmux", "kill-session", "-t", f"={name}"], capture_output=True)


# ── host_exec ────────────────────────────────────────────────────────────

def test_host_exec_runs_and_captures_output():
    r = host_ops.host_exec(USER, "echo hi && hostname")
    assert r["success"] is True
    assert r["exitCode"] == 0
    assert "hi" in r["stdout"]
    assert r["durationMs"] >= 0


def test_host_exec_nonzero_exit():
    r = host_ops.host_exec(USER, "exit 3")
    assert r["success"] is False
    assert r["exitCode"] == 3


def test_host_exec_timeout():
    r = host_ops.host_exec(USER, "sleep 5", timeout=1)
    assert r["success"] is False
    assert r["timedOut"] is True


def test_host_exec_strips_secret_env(monkeypatch):
    monkeypatch.setenv("MY_SECRET_TOKEN", "sk-abcdefg1234567890")
    r = host_ops.host_exec(USER, "echo val=${MY_SECRET_TOKEN:-ABSENT}")
    assert r["success"] is True
    # The secret-named var is not exported into the command's environment.
    assert "ABSENT" in r["stdout"]
    assert "sk-abcdefg1234567890" not in r["stdout"]


def test_host_exec_redacts_secret_in_output(monkeypatch):
    monkeypatch.setenv("MY_SECRET_TOKEN", "sk-abcdefg1234567890")
    # Even if a secret-looking token is literally printed, it is redacted.
    r = host_ops.host_exec(USER, "echo sk-abcdefg1234567890")
    assert "sk-abcdefg1234567890" not in r["stdout"]
    assert host_ops.REDACTION in r["stdout"]


def test_host_exec_requires_command():
    assert host_ops.host_exec(USER, "   ")["success"] is False


# ── tmux lifecycle (requires tmux on PATH) ─────────────────────────────────

def test_host_tmux_full_cycle(tmux_name):
    created = host_ops.host_tmux_new(USER, tmux_name, work_dir="/tmp")
    assert created["success"] is True, created
    assert created["tmux"] == tmux_name
    # Owner was recorded to the caller.
    assert ownership.owns_tmux(tmux_name, USER) is True

    sent = host_ops.host_tmux_send(USER, tmux_name, "echo FORK_MARKER_42", enter=True)
    assert sent["success"] is True
    time.sleep(1.0)

    cap = host_ops.host_tmux_capture(USER, tmux_name, lines=50)
    assert cap["success"] is True
    assert "FORK_MARKER_42" in cap["output"]


def test_host_tmux_send_forbidden_for_non_owner(tmux_name):
    assert host_ops.host_tmux_new(USER, tmux_name)["success"] is True
    # A different (non-admin) user may not drive the pane.
    r = host_ops.host_tmux_send(OTHER, tmux_name, "echo nope")
    assert r == {"success": False, "error": "Forbidden"}


def test_host_tmux_capture_forbidden_for_non_owner(tmux_name):
    assert host_ops.host_tmux_new(USER, tmux_name)["success"] is True
    r = host_ops.host_tmux_capture(OTHER, tmux_name)
    assert r == {"success": False, "error": "Forbidden"}


def test_host_tmux_new_rejects_bad_name(owner_store):
    assert host_ops.host_tmux_new(USER, "bad name; rm -rf")["success"] is False
    assert host_ops.host_tmux_new(USER, "")["success"] is False


def test_host_tmux_send_missing_session(owner_store):
    r = host_ops.host_tmux_send(USER, "ducc-nope-xyz", "echo hi")
    assert r["success"] is False
    assert "no such tmux session" in r["error"]
