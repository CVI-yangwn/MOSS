"""Automated tests for generic TUI→headless (RPC) session conversion.

These are mock-level tests: they exercise the converter registry, per-harness
detect/convert hooks, the generic orchestration (kill TUI -> resume/adopt
headless) and the API endpoint without spawning real pi/claude/codex processes.
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "moss")

from moss.services import claude_headless, codex_headless, headless_converter


def _sid(seed):
    return f"00000000-0000-4000-8000-{seed:012x}"


class FakeUser:
    def __init__(self, user_id="user:alice", username="alice"):
        self.user_id = user_id
        self.username = username


@pytest.fixture()
def cdx(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_headless, "_RUNTIME_DIR", Path(tmp_path))
    monkeypatch.setattr(codex_headless, "_KNOWN", Path(tmp_path) / "known_headless.json")
    monkeypatch.setattr(codex_headless, "_REGISTRY", Path(tmp_path) / "registry.json")
    return codex_headless


@pytest.fixture()
def cla(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_headless, "_RUNTIME_DIR", Path(tmp_path))
    monkeypatch.setattr(claude_headless, "_KNOWN", Path(tmp_path) / "known_headless.json")
    monkeypatch.setattr(claude_headless, "_REGISTRY", Path(tmp_path) / "registry.json")
    return claude_headless


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------
class TestRegistry:
    def test_supported_harnesses(self):
        assert "pi" not in headless_converter.supported_harnesses()
        assert "claude" in headless_converter.supported_harnesses()
        assert "codex" in headless_converter.supported_harnesses()


# ---------------------------------------------------------------------------
# claude converter
# ---------------------------------------------------------------------------
class TestClaudeConverter:
    def test_detect_returns_real_uuid(self):
        sid = _sid(1)
        meta = {"sessionId": sid, "cwd": "/work", "model": "claude-opus-4-6"}
        info = headless_converter._claude_detect(meta)
        assert info is not None
        assert info["session_id"] == sid
        assert info["cwd"] == "/work"

    def test_detect_rejects_non_uuid(self):
        assert headless_converter._claude_detect({"sessionId": "tmux:foo"}) is None
        assert headless_converter._claude_detect({"sessionId": ""}) is None

    def test_convert_adopts_session(self, cla):
        sid = _sid(2)
        meta = {"sessionId": sid, "cwd": "/work", "ownerUserId": "user:alice"}
        info = headless_converter._claude_detect(meta)
        result = headless_converter._claude_convert(meta, info, FakeUser(), None)
        assert result["success"] is True
        assert result["headless"] is True
        assert result["sessionId"] == sid
        assert cla.is_headless_session(sid) is True
        hmeta = cla.headless_session_meta(sid)
        assert hmeta["owner"] == "user:alice"
        assert hmeta["cwd"] == "/work"

    def test_convert_honors_model_override(self, cla):
        sid = _sid(3)
        meta = {"sessionId": sid, "cwd": "/work", "model": "old"}
        info = headless_converter._claude_detect(meta)
        result = headless_converter._claude_convert(meta, info, FakeUser(), "new-model")
        assert result["success"] is True
        assert cla.headless_session_meta(sid)["model"] == "new-model"


# ---------------------------------------------------------------------------
# codex converter
# ---------------------------------------------------------------------------
class TestCodexConverter:
    def test_detect_direct_uuid(self):
        sid = _sid(4)
        meta = {"sessionId": sid, "cwd": "/work"}
        info = headless_converter._codex_detect(meta)
        assert info["session_id"] == sid

    def test_detect_tmux_linked(self, monkeypatch):
        sid = _sid(5)
        meta = {"sessionId": "tmux:codex-x", "cwd": "/work"}
        monkeypatch.setattr(
            "moss.agent_bridge.builtin.CodexHarness._linked_jsonl_session_for_tmux",
            staticmethod(lambda tmux: {"sessionId": sid, "cwd": "/work"}),
        )
        info = headless_converter._codex_detect(meta)
        assert info["session_id"] == sid

    def test_detect_tmux_linked_failure(self, monkeypatch):
        meta = {"sessionId": "tmux:codex-y", "cwd": "/work"}
        monkeypatch.setattr(
            "moss.agent_bridge.builtin.CodexHarness._linked_jsonl_session_for_tmux",
            staticmethod(lambda tmux: None),
        )
        assert headless_converter._codex_detect(meta) is None

    def test_convert_adopts_session_and_binds_owner(self, cdx):
        sid = _sid(6)
        meta = {"sessionId": sid, "cwd": "/work", "ownerUserId": "user:alice"}
        info = headless_converter._codex_detect(meta)
        result = headless_converter._codex_convert(meta, info, FakeUser(), None)
        assert result["success"] is True
        assert cdx.is_headless_session(sid) is True
        assert cdx.headless_session_meta(sid)["owner"] == "user:alice"


# ---------------------------------------------------------------------------
# pi converter
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# generic orchestration
# ---------------------------------------------------------------------------
class TestOrchestration:
    def _patch_session(self, monkeypatch, meta):
        monkeypatch.setattr(headless_converter, "get_agent_session", lambda sid, harness=None: dict(meta))
        monkeypatch.setattr(headless_converter, "can_manage_session", lambda meta, user: True)
        killed = []
        monkeypatch.setattr("moss.session_manager.kill_tmux_session", lambda name: killed.append(name) or {"success": True})
        return killed

    def test_claude_conversion_flow(self, monkeypatch, cla):
        sid = _sid(7)
        meta = {"sessionId": sid, "harness": "claude", "kind": "claude", "cwd": "/work", "tmuxSession": "claude-abc"}
        killed = self._patch_session(monkeypatch, meta)
        result = headless_converter.convert_to_headless(sid, "claude", FakeUser())
        assert result["success"] is True
        assert result["convertedToHeadless"] is True
        assert killed == ["claude-abc"]
        assert cla.is_headless_session(sid) is True

    def test_rejects_already_headless(self, monkeypatch):
        sid = _sid(8)
        meta = {"sessionId": sid, "harness": "claude", "kind": "claude", "cwd": "/work", "headless": True}
        self._patch_session(monkeypatch, meta)
        result = headless_converter.convert_to_headless(sid, "claude", FakeUser())
        assert result["success"] is False
        assert "already headless" in result["error"]

    def test_rejects_unknown_harness(self, monkeypatch):
        sid = _sid(9)
        meta = {"sessionId": sid, "harness": "grok", "kind": "grok", "cwd": "/work"}
        self._patch_session(monkeypatch, meta)
        result = headless_converter.convert_to_headless(sid, "grok", FakeUser())
        assert result["success"] is False
        assert "No TUI→headless converter" in result["error"]

    def test_forbidden(self, monkeypatch):
        sid = _sid(10)
        meta = {"sessionId": sid, "harness": "claude", "kind": "claude", "cwd": "/work"}
        monkeypatch.setattr(headless_converter, "get_agent_session", lambda sid, harness=None: dict(meta))
        monkeypatch.setattr(headless_converter, "can_manage_session", lambda meta, user: False)
        result = headless_converter.convert_to_headless(sid, "claude", FakeUser())
        assert result["success"] is False
        assert result["error"] == "Forbidden"

    def test_detect_failure_does_not_kill(self, monkeypatch):
        meta = {"sessionId": "tmux:codex-zzz", "harness": "codex", "kind": "codex", "cwd": "/work", "tmuxSession": "codex-zzz"}
        killed = self._patch_session(monkeypatch, meta)
        monkeypatch.setattr("moss.agent_bridge.builtin.CodexHarness._linked_jsonl_session_for_tmux", lambda tmux, exact=True: None)
        result = headless_converter.convert_to_headless("tmux:codex-zzz", "codex", FakeUser())
        assert result["success"] is False
        assert killed == [], "TUI must not be killed when the session cannot be resolved"
        assert "nothing was changed" in result["error"]


# ---------------------------------------------------------------------------
# API endpoint
# ---------------------------------------------------------------------------
class TestConvertEndpoint:
    def _make_request(self, body: dict):
        from starlette.requests import Request

        payload = json.dumps(body).encode()
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/",
            "headers": [(b"x-moss-user-id", b"user:alice"), (b"x-moss-username", b"alice")],
            "server": ("testserver", 80),
            "scheme": "http",
            "query_string": b"",
        }

        async def receive():
            return {"type": "http.request", "body": payload, "more_body": False}

        return Request(scope, receive)

    def test_endpoint_dispatches(self, monkeypatch):
        from moss.api import agent as agent_api

        sid = _sid(20)
        captured = {}

        def fake_convert(session_id, harness, user, model):
            captured["session_id"] = session_id
            captured["harness"] = harness
            captured["model"] = model
            return {"success": True, "sessionId": sid, "headless": True}

        monkeypatch.setattr("moss.services.headless_converter.convert_to_headless", fake_convert)
        resp = asyncio_run(agent_api.convert_to_headless(sid, self._make_request({"harness": "claude", "model": "m1"}), "claude"))
        body = json.loads(resp.body)
        assert resp.status_code == 200
        assert body["success"] is True
        assert captured["session_id"] == sid
        assert captured["harness"] == "claude"
        assert captured["model"] == "m1"

    def test_endpoint_error_status(self, monkeypatch):
        from moss.api import agent as agent_api

        monkeypatch.setattr(
            "moss.services.headless_converter.convert_to_headless",
            lambda *a, **k: {"success": False, "error": "Session not found"},
        )
        resp = asyncio_run(agent_api.convert_to_headless("x", self._make_request({"harness": "claude"}), "claude"))
        assert resp.status_code == 400
        assert b"Session not found" in resp.body


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)
