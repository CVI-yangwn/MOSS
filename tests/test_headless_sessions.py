"""Automated tests for headless (non-TUI) harness sessions and cc switch.

These are mock-level tests: they exercise the durable registry, session
detection, model-preference persistence and the hot-switch dispatch without
spawning real codex/claude processes (which would burn quota and depend on a
healthy ebill gateway / node).
"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, "moss")

from moss.agent_bridge.base import AgentSessionCreate
from moss.services import claude_headless, codex_headless


# ---------------------------------------------------------------------------
# fixtures: isolate runtime dirs
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _isolated_queue_file(tmp_path, monkeypatch):
    # Queue writes must never touch the real ~/.moss during tests.
    monkeypatch.setattr(claude_headless, "_QUEUE_FILE", Path(tmp_path) / "claude-headless-queue.json")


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


def _sid(seed):
    return f"00000000-0000-4000-8000-{seed:012x}"


def test_codex_exec_env_drops_endpoint_override(cdx, monkeypatch):
    monkeypatch.setattr(
        "moss.agent_secrets.launch_env",
        lambda *_args: {
            "CODEX_HOME": "/tmp/codex", "CODEX_BASE_URL": "http://ebill.baidu-int.com/v1",
            "OPENAI_BASE_URL": "http://wrong.example/v1", "CODEX_API_KEY": "secret",
        },
    )
    env = cdx._exec_env("user:x", "/tmp")
    assert "CODEX_BASE_URL" not in env
    assert "OPENAI_BASE_URL" not in env
    assert env["CODEX_HOME"] == "/tmp/codex"
    assert env["CODEX_API_KEY"] == "secret"


# ---------------------------------------------------------------------------
# codex headless registry
# ---------------------------------------------------------------------------
class TestCodexHeadlessRegistry:
    def test_mark_and_detect(self, cdx):
        sid = _sid(1)
        assert cdx.is_headless_session(sid) is False
        cdx._mark_known_headless(sid, {"owner": "user:x", "cwd": "/tmp", "dangerous": False, "model": "m1"})
        assert cdx.is_headless_session(sid) is True

    def test_meta_owner_and_model(self, cdx):
        sid = _sid(2)
        cdx._mark_known_headless(sid, {"owner": "user:x", "cwd": "/tmp", "model": "m1"})
        meta = cdx.headless_session_meta(sid)
        assert meta["owner"] == "user:x"
        assert meta["model"] == "m1"
        # unknown sid -> empty
        assert cdx.headless_session_meta(_sid(99)) == {}

    def test_set_session_model_persists_and_rejects_unknown(self, cdx):
        sid = _sid(3)
        cdx._mark_known_headless(sid, {"owner": "user:x", "model": "old"})
        assert cdx.set_session_model(sid, "new-model") is True
        assert cdx.headless_session_meta(sid)["model"] == "new-model"
        assert cdx.set_session_model(_sid(98), "x") is False

    def test_forget_session_removes(self, cdx):
        sid = _sid(4)
        cdx._mark_known_headless(sid, {"owner": "user:x"})
        assert cdx.is_headless_session(sid) is True
        cdx.forget_session(sid)
        assert cdx.is_headless_session(sid) is False

    def test_zombie_process_is_not_reported_running(self, cdx, monkeypatch):
        sid = _sid(5)
        monkeypatch.setattr(cdx, "_proc_identity", lambda _pid: ("Z", "123"))
        cdx.register_running(sid, 4242, {"cwd": "/tmp"})

        assert cdx.running_pid(sid) is None
        assert sid not in cdx._load_registry()

    def test_proc_identity_handles_spaces_and_parentheses_in_comm(self, cdx, monkeypatch):
        class FakeStat:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self):
                tail = ["S"] + [str(i) for i in range(1, 19)] + ["98765"]
                return "42 (codex worker) odd) " + " ".join(tail)

        monkeypatch.setattr("builtins.open", lambda *_args, **_kwargs: FakeStat())
        assert cdx._proc_identity(42) == ("S", "98765")

    def test_reaper_does_not_compete_for_stdout(self, cdx, monkeypatch):
        sid = _sid(7)

        class ExplodingStdout:
            def read(self, *_args):
                raise AssertionError("reaper must not read stdout")

        class FakeProc:
            pid = 300
            stdout = ExplodingStdout()

            def wait(self, timeout=None):
                return 0

        cleared = []
        monkeypatch.setattr(cdx, "clear_running", lambda session_id, pid=None: cleared.append((session_id, pid)))
        cdx._reap(FakeProc(), sid, drain_stdout=False)
        assert cleared == [(sid, 300)]

    def test_resume_reaper_drains_stdout(self, cdx, monkeypatch):
        sid = _sid(8)

        class FakeStdout:
            chunks = iter((b"event\n", b""))

            def read(self, *_args):
                return next(self.chunks)

        class FakeProc:
            pid = 301
            stdout = FakeStdout()

            def wait(self, timeout=None):
                return 0

        cleared = []
        monkeypatch.setattr(cdx, "clear_running", lambda session_id, pid=None: cleared.append((session_id, pid)))
        cdx._reap(FakeProc(), sid, drain_stdout=True)
        assert cleared == [(sid, 301)]

    def test_old_reaper_does_not_clear_new_turn(self, cdx):
        sid = _sid(6)
        cdx.register_running(sid, 100, {"cwd": "/tmp"})
        cdx.register_running(sid, 200, {"cwd": "/tmp"})

        cdx.clear_running(sid, 100)

        assert cdx._load_registry()[sid]["pid"] == 200

    def test_create_signature_accepts_model_and_api_key(self, cdx, monkeypatch):
        import subprocess as _sp

        captured = {}

        class FakeProc:
            pid = 4242
            stdout = None

        def fake_popen(cmd, **kw):
            captured["cmd"] = cmd
            captured["env"] = kw.get("env", {})
            captured["cwd"] = kw.get("cwd")
            return FakeProc()

        monkeypatch.setattr(_sp, "Popen", fake_popen)
        monkeypatch.setattr(cdx, "_wait_for_session_id", lambda *a, **k: (_sid(10), []))
        monkeypatch.setattr(cdx, "_exec_env", lambda o, c: {})
        monkeypatch.setattr(cdx, "_reap", lambda *a, **k: None)

        res = cdx.create_session("user:x", "/tmp", "hi", False, "n1", "gpt-x", "sk-123")
        assert res["success"] is True
        assert res["sessionId"] == _sid(10)
        assert "-m" in captured["cmd"] and "gpt-x" in captured["cmd"]
        assert "--skip-git-repo-check" in captured["cmd"]
        assert captured["env"].get("CODEX_MODEL") == "gpt-x"
        assert captured["env"].get("CODEX_API_KEY") == "sk-123"
        assert cdx.is_headless_session(_sid(10)) is True

    def test_send_signature_adds_model_flag_and_rejects_empty(self, cdx, monkeypatch):
        import subprocess as _sp

        captured = {}
        sid = _sid(11)
        cdx._mark_known_headless(sid, {"owner": "user:x", "cwd": "/tmp", "dangerous": False})

        class FakeProc:
            pid = 4243
            stdout = None

        def fake_popen(cmd, **kw):
            captured["cmd"] = cmd
            return FakeProc()

        monkeypatch.setattr(_sp, "Popen", fake_popen)
        monkeypatch.setattr(cdx, "_exec_env", lambda o, c, **k: {})
        monkeypatch.setattr(cdx, "_reap", lambda *a, **k: None)
        monkeypatch.setattr(cdx, "running_pid", lambda s: None)

        assert cdx.send_message(sid, "  ", "user:x")["success"] is False  # empty
        res = cdx.send_message(sid, "do it", "user:x", "/tmp", False, "deepseek-v4-pro")
        assert res["success"] is True
        assert "-m" in captured["cmd"] and "deepseek-v4-pro" in captured["cmd"]
        assert "resume" in captured["cmd"] and sid in captured["cmd"]
        assert "--skip-git-repo-check" in captured["cmd"]


# ---------------------------------------------------------------------------
# claude headless registry
# ---------------------------------------------------------------------------
class TestClaudeHeadlessRegistry:
    def test_mark_detect_meta(self, cla):
        sid = _sid(21)
        cla._mark_known_headless(sid, {"owner": "user:x", "cwd": "/tmp", "model": "m1", "dangerous": True})
        assert cla.is_headless_session(sid) is True
        assert cla.headless_session_meta(sid)["owner"] == "user:x"
        assert cla.list_known_sessions()[sid]["model"] == "m1"

    def test_set_and_forget(self, cla):
        sid = _sid(22)
        cla._mark_known_headless(sid, {"owner": "user:x", "model": "a"})
        assert cla.set_session_model(sid, "b") is True
        assert cla.headless_session_meta(sid)["model"] == "b"
        assert cla.set_session_model(_sid(97), "x") is False
        cla.forget_session(sid)
        assert cla.is_headless_session(sid) is False

    def test_create_no_model_flag_by_default(self, cla, monkeypatch):
        """create must NOT pass --model (explicit opus-4-6 flag hangs on ebill)."""
        import subprocess as _sp

        captured = {}

        class FakeProc:
            pid = 4244
            stdout = None
            def poll(self): return None

        def fake_popen(cmd, **kw):
            captured["cmd"] = cmd
            return FakeProc()

        monkeypatch.setattr(_sp, "Popen", fake_popen)
        monkeypatch.setattr(cla, "_read_stream_events", lambda *a, **k: None)
        monkeypatch.setattr(cla, "_exec_env", lambda o, c, m=None: {})
        monkeypatch.setattr(cla, "_reap", lambda *a, **k: None)

        # simulate init event setting sid
        def fake_stream_events(proc, handler, diagnostic=None):
            handler({"type": "system", "subtype": "init", "session_id": _sid(30)})
        monkeypatch.setattr(cla, "_read_stream_events", fake_stream_events)

        res = cla.create_session("user:x", "/tmp", "hi", False, "n", "claude-opus-4-6")
        assert res["success"] is True
        assert "--model" not in captured["cmd"]
        # model stored for later send
        assert cla.headless_session_meta(_sid(30))["model"] == "claude-opus-4-6"

    def test_create_root_omits_dangerous_flag(self, cla, monkeypatch):
        import subprocess as _sp

        captured = {}

        class FakeProc:
            pid = 4246
            stdout = None
            def poll(self): return None

        def fake_popen(cmd, **kw):
            captured["cmd"] = cmd
            return FakeProc()

        monkeypatch.setattr(_sp, "Popen", fake_popen)
        monkeypatch.setattr(cla.os, "geteuid", lambda: 0)
        monkeypatch.setattr(cla, "_exec_env", lambda *_args: {})
        monkeypatch.setattr(cla, "_read_stream_events", lambda proc, handler, diagnostic=None: handler({
            "type": "result", "session_id": _sid(32),
        }))
        monkeypatch.setattr(cla, "_wait_and_clear", lambda *_args: None)
        monkeypatch.setattr(cla, "_append_history_event", lambda *_args: None)

        result = cla.create_session("user:x", "/tmp", "hi", True)

        assert result["success"] is True
        assert "--dangerously-skip-permissions" not in captured["cmd"]

    def test_create_reports_non_json_startup_error(self, cla, monkeypatch):
        import subprocess as _sp

        class FakeProc:
            pid = 4247
            stdout = None
            def poll(self): return 1
            def kill(self): raise AssertionError("already exited")

        monkeypatch.setattr(_sp, "Popen", lambda *a, **k: FakeProc())
        monkeypatch.setattr(cla.os, "geteuid", lambda: 0)
        monkeypatch.setattr(cla, "_exec_env", lambda *_args: {})
        monkeypatch.setattr(cla, "_read_stream_events", lambda proc, handler, diagnostic=None: diagnostic(
            "startup failed with sk-secret and moss-mcp-token"
        ))

        result = cla.create_session("user:x", "/tmp", "hi", True)

        assert result["success"] is False
        assert "startup failed" in result["error"]
        assert "sk-secret" not in result["error"]
        assert "moss-mcp-token" not in result["error"]
        assert result["error"].count("<redacted>") == 2

    def test_headless_history_persists_stream_events(self, cla, tmp_path, monkeypatch):
        sid = _sid(41)
        monkeypatch.setattr(cla, "_HISTORY_DIR", tmp_path)
        cla._append_history_event(sid, cla._user_event("hello"))
        cla._append_history_event(sid, {
            "type": "assistant",
            "message": {"model": "m", "content": [{"type": "text", "text": "world"}]},
        })

        messages = cla.parse_headless_history(sid, 20, 0)

        assert [message["role"] for message in messages] == ["user", "assistant"]
        assert messages[0]["content"] == "hello"
        assert messages[1]["parts"][0]["text"] == "world"

    def test_send_root_omits_dangerous_flag(self, cla, monkeypatch):
        import subprocess as _sp
        captured = {}
        sid = _sid(42)
        cla._mark_known_headless(sid, {"owner": "user:x", "cwd": "/tmp"})

        class FakeProc:
            pid = 4248
            stdout = None

        monkeypatch.setattr(_sp, "Popen", lambda cmd, **kw: captured.setdefault("cmd", cmd) and FakeProc())
        monkeypatch.setattr(cla.os, "geteuid", lambda: 0)
        monkeypatch.setattr(cla, "_exec_env", lambda *_args: {})
        monkeypatch.setattr(cla, "_reap", lambda *_args: None)
        monkeypatch.setattr(cla, "running_pid", lambda _sid: None)

        result = cla.send_message(sid, "go", "user:x", "/tmp", True)

        assert result["success"] is True
        assert "--dangerously-skip-permissions" not in captured["cmd"]

    def test_send_uses_model_flag(self, cla, monkeypatch):
        import subprocess as _sp

        captured = {}
        sid = _sid(31)
        cla._mark_known_headless(sid, {"owner": "user:x", "cwd": "/tmp", "model": "claude-sonnet-5-thinking-kiro", "dangerous": False})

        class FakeProc:
            pid = 4245
            stdout = None

        def fake_popen(cmd, **kw):
            captured["cmd"] = cmd
            return FakeProc()

        monkeypatch.setattr(_sp, "Popen", fake_popen)
        monkeypatch.setattr(cla, "_exec_env", lambda o, c, m=None: {})
        monkeypatch.setattr(cla, "_reap", lambda *a, **k: None)
        monkeypatch.setattr(cla, "running_pid", lambda s: None)

        res = cla.send_message(sid, "go", "user:x", "/tmp", False, "claude-sonnet-5-thinking-kiro")
        assert res["success"] is True
        assert "--model" in captured["cmd"] and "claude-sonnet-5-thinking-kiro" in captured["cmd"]
        assert "--resume" in captured["cmd"] and sid in captured["cmd"]

    def test_create_stuck_turn_replaced_on_send(self, cla, monkeypatch):
        """A createOnly process that never replied is replaced by send (stuck guard)."""
        import subprocess as _sp

        started = {"ts": 1000.0}
        sid = _sid(32)
        cla._mark_known_headless(sid, {"owner": "user:x", "cwd": "/tmp", "dangerous": False})

        class FakeProc:
            pid = 4246
            stdout = None

        def fake_popen(cmd, **kw):
            return FakeProc()

        monkeypatch.setattr(_sp, "Popen", fake_popen)
        monkeypatch.setattr(cla, "_exec_env", lambda o, c, m=None: {})
        monkeypatch.setattr(cla, "_reap", lambda *a, **k: None)
        # running_pid returns a pid while the createOnly entry is > 30s old
        monkeypatch.setattr(cla, "running_pid", lambda s: 4246)
        monkeypatch.setattr(cla, "_load_registry", lambda: {sid: {"pid": 4246, "started": 1000.0, "createOnly": True}})
        monkeypatch.setattr(claude_headless.time, "time", lambda: 2000.0)
        killed = {"n": 0}
        monkeypatch.setattr(cla, "kill_session", lambda s: killed.__setitem__("n", killed["n"] + 1) or True)

        res = cla.send_message(sid, "go", "user:x", "/tmp", False)
        assert res["success"] is True
        assert killed["n"] == 1  # stuck create process was killed


# ---------------------------------------------------------------------------
# cc switch: AgentSessionCreate.model + headless dispatch
# ---------------------------------------------------------------------------
class TestCcSwitch:
    def test_agent_session_create_has_model_field(self):
        fields = {f.name for f in AgentSessionCreate.__dataclass_fields__.values()}
        assert "model" in fields
        assert "headless" in fields

    def test_headless_model_switch_dispatch_codex(self, monkeypatch):
        from moss.services import agent_sessions as svc
        import moss.services.codex_headless as ch

        monkeypatch.setattr(ch, "is_headless_session", lambda sid: True)
        monkeypatch.setattr(ch, "set_session_model", lambda sid, m: True)
        res = svc._headless_model_switch("sid-1", "codex", "gpt-x")
        assert res is not None and res["success"] is True
        assert res["headless"] is True and res["applies"] == "next_turn"

    def test_headless_model_switch_dispatch_claude(self, monkeypatch):
        from moss.services import agent_sessions as svc
        import moss.services.claude_headless as ch

        monkeypatch.setattr(ch, "is_headless_session", lambda sid: True)
        monkeypatch.setattr(ch, "set_session_model", lambda sid, m: True)
        res = svc._headless_model_switch("sid-2", "claude", "m-new")
        assert res is not None and res["success"] is True

    def test_headless_model_switch_returns_none_for_tmux(self, monkeypatch):
        """Non-headless sessions must fall through (return None)."""
        from moss.services import agent_sessions as svc
        import moss.services.codex_headless as ch

        monkeypatch.setattr(ch, "is_headless_session", lambda sid: False)
        assert svc._headless_model_switch("tmux-session", "codex", "gpt-x") is None

    def test_headless_model_switch_set_failure(self, monkeypatch):
        from moss.services import agent_sessions as svc
        import moss.services.claude_headless as ch

        monkeypatch.setattr(ch, "is_headless_session", lambda sid: True)
        monkeypatch.setattr(ch, "set_session_model", lambda sid, m: False)
        res = svc._headless_model_switch("sid-3", "claude", "m")
        assert res is not None and res["success"] is False


class TestClaudeHeadlessMCP:
    def test_mcp_allowed_tools_reads_owner_claude_json(self, cla, monkeypatch, tmp_path):
        """--allowedTools patterns derive from the owner's .claude.json mcpServers."""
        claude_home = tmp_path / "claude"
        claude_home.mkdir(parents=True)
        (claude_home / ".claude.json").write_text(json.dumps({
            "mcpServers": {
                "moss_echo": {"command": "python3", "args": ["/tmp/mcp_echo_server.py"]},
                "fs": {"command": "python3", "args": ["fs.py"]},
            }
        }))
        monkeypatch.setattr(claude_headless, "_claude_home_for_owner", lambda owner: str(claude_home))
        patterns = claude_headless._mcp_allowed_tools("user:x")
        assert "mcp__moss_echo__*" in patterns
        assert "mcp__fs__*" in patterns

    def test_mcp_allowed_tools_ignores_bad_config(self, cla, monkeypatch, tmp_path):
        claude_home = tmp_path / "claude2"
        claude_home.mkdir(parents=True)
        (claude_home / ".claude.json").write_text("not json {")
        monkeypatch.setattr(claude_headless, "_claude_home_for_owner", lambda owner: str(claude_home))
        assert claude_headless._mcp_allowed_tools("user:x") == []

    def test_send_appends_allowed_tools_for_mcp(self, cla, monkeypatch, tmp_path):
        """send_message cmd carries --allowedTools for each configured MCP server."""
        import subprocess as _sp
        sid = _sid(41)
        cla._mark_known_headless(sid, {"owner": "user:x", "cwd": "/tmp", "model": "deepseek-v4-flash", "dangerous": False})
        captured = {}

        class FakeProc:
            pid = 4247
            stdout = None

        def fake_popen(cmd, **kw):
            captured["cmd"] = cmd
            return FakeProc()

        monkeypatch.setattr(_sp, "Popen", fake_popen)
        monkeypatch.setattr(cla, "_exec_env", lambda o, c, m=None: {})
        monkeypatch.setattr(cla, "_reap", lambda *a, **k: None)
        monkeypatch.setattr(cla, "running_pid", lambda s: None)
        monkeypatch.setattr(claude_headless, "_mcp_allowed_tools", lambda o: ["mcp__moss_echo__*", "mcp__fs__*"])

        res = cla.send_message(sid, "go", "user:x", "/tmp", False, "deepseek-v4-flash")
        assert res["success"] is True
        cmd = captured["cmd"]
        assert "--allowedTools" in cmd
        assert "mcp__moss_echo__*" in cmd
        assert "mcp__fs__*" in cmd
        assert "--model" in cmd and "deepseek-v4-flash" in cmd


def test_headless_exec_env_drops_inherited_tmux_pane(monkeypatch):
    from moss.services import claude_headless, codex_headless
    import moss.agent_secrets as secrets

    monkeypatch.setenv("TMUX", "/tmp/tmux-0/default,1,373")
    monkeypatch.setenv("TMUX_PANE", "%373")
    monkeypatch.setattr(secrets, "launch_env", lambda *a, **k: {})
    for env in (claude_headless._exec_env("user:alice", "/tmp"), codex_headless._exec_env("user:alice", "/tmp")):
        assert "TMUX" not in env and "TMUX_PANE" not in env


def test_headless_send_while_busy_is_queued_and_drained_in_order(monkeypatch):
    from moss.services import claude_headless

    sid = "11111111-2222-3333-4444-555555555555"
    started = []
    running = {"pid": 4242}
    monkeypatch.setattr(claude_headless, "running_pid", lambda _sid: running["pid"])
    monkeypatch.setattr(claude_headless, "_dispatch", lambda s, m, *a: started.append(m) or {"success": True})
    claude_headless.clear_queue(sid)

    first = claude_headless.send_message(sid, "one", "user:alice", "/tmp")
    second = claude_headless.send_message(sid, "two", "user:alice", "/tmp")
    assert first["queued"] and first["queuePosition"] == 1
    assert second["queuePosition"] == 2 and started == []

    running["pid"] = None
    claude_headless._drain_queue(sid)
    assert started == ["one"]
    claude_headless._drain_queue(sid)
    assert started == ["one", "two"] and claude_headless.queued_count(sid) == 0


def test_headless_interrupt_drops_queued_messages(monkeypatch):
    from moss.services import claude_headless

    sid = "66666666-2222-3333-4444-555555555555"
    monkeypatch.setattr(claude_headless, "running_pid", lambda _sid: None)
    claude_headless._enqueue(sid, {"message": "later"})
    assert claude_headless.interrupt(sid) is True
    assert claude_headless.queued_count(sid) == 0


def test_create_refuses_owner_without_api_key(monkeypatch):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions
    import moss.agent_secrets as agent_secrets

    called = []
    monkeypatch.setattr(agent_secrets, "owner_has_credentials", lambda *_a: False)
    monkeypatch.setattr(agent_sessions.default_registry, "create_session", lambda *a: called.append(a))
    result = agent_sessions.create_agent_session(CurrentUser("user:shared", "shared"), None, "/tmp", None, True, "claude")
    assert result["success"] is False and result["code"] == "missing_credentials"
    assert called == []


def test_headless_queue_survives_restart_without_api_keys(monkeypatch, tmp_path):
    from moss.services import claude_headless

    sid = "77777777-2222-3333-4444-555555555555"
    queue_file = tmp_path / "queue.json"
    monkeypatch.setattr(claude_headless, "_QUEUE_FILE", queue_file)
    monkeypatch.setattr(claude_headless, "_QUEUE", {})
    claude_headless._enqueue(sid, {"message": "next", "owner": "user:alice", "api_key": "sk-secret"})
    assert "sk-secret" not in queue_file.read_text()

    # simulate a fresh process: memory is empty, the file is not
    monkeypatch.setattr(claude_headless, "_QUEUE", {})
    started = []
    monkeypatch.setattr(claude_headless, "running_pid", lambda _sid: None)
    monkeypatch.setattr(claude_headless, "_dispatch", lambda s, m, *a: started.append((s, m)) or {"success": True})
    monkeypatch.setattr(claude_headless.threading, "Thread",
                        lambda target, args, daemon: type("T", (), {"start": lambda self: target(*args)})())
    assert claude_headless.resume_queues() == 1
    assert started == [(sid, "next")]
    assert claude_headless.queued_count(sid) == 0
    assert json.loads(queue_file.read_text()) == {}


def test_owner_headless_env_does_not_inherit_operator_token(monkeypatch):
    import moss.agent_secrets as secrets
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "operator-token")
    monkeypatch.setattr(secrets, "launch_env", lambda *a, **k: {"CLAUDE_CONFIG_DIR": "/x"})
    env = claude_headless._exec_env("user:alice", "/tmp")
    assert "ANTHROPIC_AUTH_TOKEN" not in env and env["CLAUDE_CONFIG_DIR"] == "/x"


def test_credentials_check_ignores_operator_token(monkeypatch, tmp_path):
    import moss.agent_secrets as secrets
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "operator-token")
    monkeypatch.setattr(secrets, "get_owner_config_mode", lambda *a: {"mode": "isolated", "chosen": True, "has_saved_secrets": False, "needs_choice": False})
    monkeypatch.setattr(secrets, "get_owner_config", lambda *a: {})
    monkeypatch.setattr(secrets, "_providers_default_pool", lambda *a: {})
    monkeypatch.setattr(secrets, "owner_harness_home", lambda *a: str(tmp_path))
    assert secrets.owner_has_credentials("user:nokey", "claude") is False
