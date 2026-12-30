"""Regression tests for the end-to-end New Chat fixes (backend + frontend)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from moss import agent_secrets, session_manager as sm
from moss.agent_bridge import agy, hermes as hermes_mod
from moss.agent_bridge.base import AgentSessionCreate, HarnessResult
from moss.api import sessions as sessions_api
from moss.auth import CurrentUser
from moss.services import codex_headless
from moss.services.agents import control as agent_control
from moss.services.agents import discovery as agent_discovery


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_claude_create_is_fast_and_auto_trust_runs_async(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sleeps = []
    async_calls = []

    monkeypatch.setattr(sm.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    import moss.paths as paths
    monkeypatch.setattr(paths, "find_claude_bin", lambda: "/usr/bin/claude")
    monkeypatch.setattr(sm.time, "sleep", lambda sec: sleeps.append(sec))
    monkeypatch.setattr(sm.subprocess, "run", lambda args, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(sm, "_write_tmux_launcher", lambda name, setup, cmd: "/tmp/claude-fast.sh")
    monkeypatch.setattr(sm, "launch_env", lambda *a: {"MOSS_CONFIG_MODE": "system"})
    monkeypatch.setattr(sm, "_auto_trust_workspace_async", lambda name: async_calls.append(name))
    monkeypatch.setattr(
        sm,
        "_auto_trust_workspace",
        lambda name: (_ for _ in ()).throw(AssertionError("should not run synchronously")),
    )

    res = sm.create_tmux_session("claude-fast", str(work_dir), agent_type="claude", owner_user_id="user:alice")
    assert res["success"] is True
    assert async_calls == ["claude-fast"]
    assert sum(sleeps) <= 0.6, sleeps


@pytest.mark.parametrize(
    "agent_type,expected_fragment",
    [
        ("claude", " -- '- check this'"),
        ("codex", " -- '- check this'"),
        ("agy", " -i='- check this'"),
        ("hermes", " --query='- check this'"),
    ],
)
def test_leading_dash_initial_prompt_is_protected_for_all_harnesses(tmp_path, monkeypatch, agent_type, expected_fragment):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_bin = tmp_path / "agent-bin"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    monkeypatch.setenv("MOSS_AGY_BIN", str(fake_bin))
    monkeypatch.setenv("MOSS_HERMES_BIN", str(fake_bin))
    monkeypatch.setattr(sm.shutil, "which", lambda name: str(fake_bin) if name in ("tmux", "codex") else None)
    import moss.paths as paths
    monkeypatch.setattr(paths, "find_claude_bin", lambda: str(fake_bin))
    monkeypatch.setattr(sm, "_find_hermes_cli_command", lambda: str(fake_bin))
    monkeypatch.setattr(sm.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sm, "_auto_trust_workspace_async", lambda _n: None)
    monkeypatch.setattr(sm, "_auto_trust_codex_async", lambda _n: None)
    monkeypatch.setattr(sm.subprocess, "run", lambda args, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(sm, "launch_env", lambda *a: {"MOSS_CONFIG_MODE": "system"})

    cmds = []
    monkeypatch.setattr(sm, "_write_tmux_launcher", lambda name, setup, cmd: cmds.append(cmd) or "/tmp/l.sh")

    res = sm.create_tmux_session(
        f"dash-{agent_type}",
        str(work_dir),
        agent_type=agent_type,
        owner_user_id="user:alice",
        initial_prompt="- check this",
        model="custom-model-x",
    )
    assert res["success"] is True, res
    assert expected_fragment in cmds[0], cmds[0]
    assert "custom-model-x" in cmds[0], cmds[0]


def test_tmux_tree_new_window_agy_works_in_system_mode(tmp_path, monkeypatch):
    home = tmp_path / "real-home"
    home.mkdir()
    agy_bin = tmp_path / "agy"
    agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    agy_bin.chmod(0o755)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MOSS_AGY_BIN", str(agy_bin))
    monkeypatch.setenv("MOSS_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(sessions_api, "current_user", lambda req: SimpleNamespace(user_id="user:alice", username="alice"))
    monkeypatch.setattr(sessions_api, "launch_env", lambda *a: {"MOSS_CONFIG_MODE": "system"})
    monkeypatch.setattr(sessions_api, "audit_lifecycle", lambda *a, **kw: None)
    monkeypatch.setattr(
        sessions_api.subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(
            args, 0, stdout="2\t@20\t%21" if "new-window" in args else "", stderr=""
        ),
    )

    launchers = []
    monkeypatch.setattr(
        sm,
        "_write_tmux_launcher",
        lambda name, setup, cmd: launchers.append((list(setup), cmd)) or str(tmp_path / "agy-sys.sh"),
    )

    body = json.dumps({"cwd": str(tmp_path), "command": "agy"}).encode()

    async def receive():
        return {"type": "http.request", "body": body}

    req = Request({"type": "http", "headers": [], "query_string": b""}, receive)
    resp = asyncio.run(sessions_api.tmux_tree_new_window("mixed", req))
    assert resp.status_code == 200
    setup, cmd = launchers[0]
    assert f"HOME={home}" in cmd
    assert "unset GEMINI_API_KEY" not in "\n".join(setup)


def test_create_agent_session_cache_preserves_window_index(monkeypatch):
    fake_user = CurrentUser(user_id="user:alice", username="alice", role="user")
    monkeypatch.setattr(agent_secrets, "owner_has_credentials", lambda *a: True)
    monkeypatch.setattr(agent_control, "set_tmux_owner", lambda *a: None)
    monkeypatch.setattr(agent_control, "clear_agent_session_cache", lambda: None)
    monkeypatch.setattr(
        agent_control.default_registry,
        "create_session",
        lambda harness, spec: HarnessResult(True, {
            "name": "my-agy",
            "tmuxSession": "my-agy:0",
            "sessionId": "tmux:agy:%9",
            "tmuxPaneId": "%9",
        }),
    )

    res = agent_control.create_agent_session(
        fake_user, "my-agy", "/tmp", None, True, "agy"
    )
    assert res["success"] is True
    cached = agent_discovery._SESSION_ID_CACHE.get(("agy", "tmux:agy:%9"))
    assert cached is not None
    assert cached["tmuxSession"] == "my-agy:0"
    assert cached["inTmux"] == "my-agy:0"


def test_system_mode_launch_env_registers_lifecycle_hooks_for_all_harnesses(tmp_path, monkeypatch):
    home = tmp_path / "sys-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MOSS_SYSTEM_HOOKS", "1")
    monkeypatch.setattr(agent_secrets, "get_owner_config_mode", lambda uid: {"mode": "system"})

    hermes_called = []
    monkeypatch.setattr(
        "moss.services.hermes_hooks.install_hermes_lifecycle_hooks",
        lambda: hermes_called.append(True),
    )

    assert agent_secrets.launch_env("user:alice", "hermes", str(tmp_path)) == {"MOSS_CONFIG_MODE": "system"}
    assert hermes_called == [True]

    assert agent_secrets.launch_env("user:alice", "agy", str(tmp_path)) == {"MOSS_CONFIG_MODE": "system"}
    agy_hooks = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
    assert "moss-lifecycle" in agy_hooks

    # Pre-seed user codex hook to verify non-destructive merge.
    codex_dir = home / ".codex"
    codex_dir.mkdir()
    (codex_dir / "hooks.json").write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo user-hook"}]}]}}),
        encoding="utf-8",
    )
    assert agent_secrets.launch_env("user:alice", "codex", str(tmp_path)) == {"MOSS_CONFIG_MODE": "system"}
    codex_hooks = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))
    stop_cmds = [h["command"] for entry in codex_hooks["hooks"]["Stop"] for h in entry["hooks"]]
    assert "echo user-hook" in stop_cmds
    assert any("moss_lifecycle_event.sh Stop codex" in c for c in stop_cmds)


def test_codex_headless_passes_bypass_hook_trust(tmp_path, monkeypatch):
    recorded = {}

    class FakeProc:
        stdout = iter([])
        pid = 12345

        def poll(self):
            return 0

    def fake_popen(cmd, **kw):
        recorded["cmd"] = list(cmd)
        return FakeProc()

    monkeypatch.setattr(codex_headless, "_codex_cli", lambda: "/usr/bin/codex")
    monkeypatch.setattr(codex_headless, "_exec_env", lambda owner, cwd: {})
    monkeypatch.setattr(codex_headless.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        codex_headless,
        "_wait_for_session_id",
        lambda *a, **kw: ("019d0000-0000-7000-8000-000000000001", []),
    )
    monkeypatch.setattr(codex_headless, "register_running", lambda *a, **kw: None)
    monkeypatch.setattr(codex_headless, "_mark_known_headless", lambda *a, **kw: None)
    monkeypatch.setattr(codex_headless, "_reap", lambda *a, **kw: None)

    res = codex_headless.create_session("user:alice", str(tmp_path), prompt="hello", dangerous=True)
    assert res["success"] is True
    assert "--dangerously-bypass-hook-trust" in recorded["cmd"]


def test_create_tmux_session_rolls_back_zombie_on_send_keys_failure(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    calls = []

    def fake_run(args, **kw):
        calls.append(args)
        if args[:2] == ["tmux", "send-keys"]:
            raise subprocess.CalledProcessError(1, args, stderr="can't find pane")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sm.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    import moss.paths as paths
    monkeypatch.setattr(paths, "find_claude_bin", lambda: "/usr/bin/claude")
    monkeypatch.setattr(sm.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm, "_write_tmux_launcher", lambda *a: "/tmp/fail.sh")
    monkeypatch.setattr(sm, "launch_env", lambda *a: {"MOSS_CONFIG_MODE": "system"})

    res = sm.create_tmux_session("zombie-test", str(work_dir), agent_type="claude", owner_user_id="user:alice")
    assert res["success"] is False
    assert ["tmux", "kill-session", "-t", "zombie-test"] in calls


def test_agy_and_hermes_roll_back_tmux_when_pane_query_fails(tmp_path, monkeypatch):
    killed = []
    monkeypatch.setattr(
        "moss.sessions.tmux_launch.create_tmux_session",
        lambda *a, **kw: {"success": True, "name": "orphan-pane"},
    )
    monkeypatch.setattr(
        "moss.sessions.tmux_sessions.kill_tmux_session",
        lambda name: killed.append(name) or {"success": True},
    )

    def fail_display(args, **kw):
        raise subprocess.CalledProcessError(1, args, stderr="no session")

    monkeypatch.setattr(agy.subprocess, "run", fail_display)
    monkeypatch.setattr(hermes_mod.subprocess, "run", fail_display)

    r1 = agy.AgyHarness().create_session(AgentSessionCreate(cwd=str(tmp_path), name="orphan-pane"))
    assert r1.success is False
    r2 = hermes_mod.HermesHarness().create_session(AgentSessionCreate(cwd=str(tmp_path), name="orphan-pane"))
    assert r2.success is False
    assert killed == ["orphan-pane", "orphan-pane"]


def test_frontend_new_chat_startup_problem_epoch_attachments_and_cluster_node():
    html = (REPO_ROOT / "moss" / "static" / "index.html").read_text(encoding="utf-8")

    # 1. visibleStartupProblem is rendered on BOTH home screen and chat view (not unscoped startupProblem).
    assert html.count('v-if="visibleStartupProblem"') >= 2
    assert 'v-if="startupProblem"' not in html
    assert "openStartupProblemPane()" in html

    # 2. openCreatedSession guards with selectionEpoch and stops early on startupProblem.
    m_open = re.search(r"async function openCreatedSession\(data, agentType, expectedEpoch\)\s*\{[\s\S]*?\n    \}", html)
    assert m_open is not None
    open_body = m_open.group(0)
    assert "selectionEpoch === startEpoch" in open_body
    assert "hasStartupError()" in open_body

    # 3. Home quick chat supports attachments, model override, and restores prompt on immediate startup error.
    assert 'v-if="quickAttachments.length"' in html
    assert '@paste="handleQuickPaste"' in html
    assert "editQuickModel()" in html
    assert "quickStartStage" in html
    assert "quickPrompt.value = rawPrompt" in html

    # 4. Create modal shows Model for both tmux and headless, auto-creates local dir, and routes remote nodeId.
    assert '<div v-if="headlessRpc" style="display:flex;align-items:center;gap:8px;margin-bottom:8px">\n          <label style="margin:0;flex-shrink:0">Model</label>' not in html
    m_create = re.search(r"async function createSession\(\)\s*\{[\s\S]*?\n    \}", html)
    assert m_create is not None
    create_body = m_create.group(0)
    assert "/api/cluster/sessions" in create_body
    assert "payload.nodeId = targetNodeId" in create_body
    assert "/api/mkdir" in create_body

    # 5. Syntax check all inline scripts with node --check.
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, flags=re.S | re.I)
    assert scripts
    for idx, block in enumerate(scripts):
        with tempfile.NamedTemporaryFile("w", suffix=f"_{idx}.js", delete=False, encoding="utf-8") as tmp:
            tmp.write(block)
            js_path = tmp.name
        try:
            proc = subprocess.run(["node", "--check", js_path], capture_output=True, text=True, timeout=15)
            assert proc.returncode == 0, f"Script block {idx} failed node --check: {proc.stderr}"
        finally:
            os.unlink(js_path)


def test_agy_reuses_host_native_oauth_home_only_for_host_user_without_api_key(tmp_path, monkeypatch):
    import getpass

    home = tmp_path / "host-home"
    token = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    token.parent.mkdir(parents=True)
    token.write_text("oauth-placeholder", encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MOSS_SYSTEM_HOOKS", "1")
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "agent_homes"))
    monkeypatch.setattr(agent_secrets, "get_owner_config_mode", lambda uid: {"mode": "isolated"})
    monkeypatch.setattr(agent_secrets, "get_owner_config", lambda uid, h: {})

    os_user = getpass.getuser()
    # 1. Host OS user with native OAuth login and no separate agy api_key reuses native HOME.
    host_env = agent_secrets.launch_env(f"user:{os_user}", "agy", str(tmp_path))
    assert "MOSS_AGY_HOME" not in host_env
    hooks = json.loads((home / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
    assert "moss-lifecycle" in hooks

    # 2. A distinct logical user stays isolated and never inherits the host's native OAuth token.
    other_env = agent_secrets.launch_env("user:other_person_xyz", "agy", str(tmp_path))
    assert "MOSS_AGY_HOME" in other_env
    assert str(tmp_path / "agent_homes") in other_env["MOSS_AGY_HOME"]

    # 3. Host OS user with an explicit MOSS agy API key stays isolated.
    monkeypatch.setattr(agent_secrets, "get_owner_config", lambda uid, h: {"api_key": "explicit-key"})
    key_env = agent_secrets.launch_env(f"user:{os_user}", "agy", str(tmp_path))
    assert "MOSS_AGY_HOME" in key_env
    assert key_env["GEMINI_API_KEY"] == "explicit-key"

