"""Regression tests for host default user resolution, mobile identity, and system vs isolated config modes."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import MagicMock

from starlette.requests import Request

from moss import agent_secrets, auth, session_manager
from moss.api import auth as auth_api
from moss.api import canvas as canvas_api
from moss.api import settings as settings_api
from moss.api import ws as ws_api
from moss.services import claude_headless, codex_headless


REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_request(
    path: str = "/api/auth/me",
    method: str = "GET",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
        "server": ("127.0.0.1", 8866),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def _isolate_secrets(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))


def test_fresh_mobile_request_resolves_to_host_user(tmp_path, monkeypatch):
    _isolate_secrets(tmp_path, monkeypatch)
    monkeypatch.delenv("MOSS_DEFAULT_USER", raising=False)

    expected_os_user = auth.host_os_username()
    assert expected_os_user
    assert auth.default_username() == expected_os_user

    # Simulate a fresh mobile browser with no cookies and no X-MOSS-* headers.
    req = _make_request("/api/auth/me")
    user = auth.current_user(req)
    assert user.username == expected_os_user
    assert user.user_id == f"user:{expected_os_user.lower()}"
    assert user.authenticated is False
    if expected_os_user != "shared":
        assert user.is_admin is True

    resp = asyncio.run(auth_api.me(req))
    payload = json.loads(resp.body)
    assert payload["username"] == expected_os_user
    assert payload["default_username"] == expected_os_user
    # Brand-new users default to system mode out of the box without blocking modal.
    assert payload["config_mode"] == "system"
    assert payload["needs_config_choice"] is False

    # WebSocket fallback without cookie or ?user= also resolves to host user.
    fake_ws = MagicMock()
    fake_ws.cookies = {}
    fake_ws.query_params = {}
    ws_user = ws_api._ws_user(fake_ws)
    assert ws_user.username == expected_os_user
    assert ws_user.user_id == f"user:{expected_os_user.lower()}"


def test_startup_scripts_and_canvas_do_not_hardcode_personal_default():
    for rel in ("scripts/restart_moss.sh", "scripts/bootstrap.sh"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "MOSS_DEFAULT_USER=\"${MOSS_DEFAULT_USER:-$MOSS_HOST_USER}\"" in text, f"{rel} should derive default user from host OS user"

    captured = {}

    def fake_list_agent_sessions(user, include_dead=True):
        captured["user"] = user
        return []

    import moss.services.agent_sessions as agent_sessions_mod
    orig = agent_sessions_mod.list_agent_sessions
    orig_moss_user = os.environ.pop("MOSS_USER", None)
    orig_def_user = os.environ.pop("MOSS_DEFAULT_USER", None)
    try:
        agent_sessions_mod.list_agent_sessions = fake_list_agent_sessions
        canvas_api._discover_sessions()
        assert captured["user"].username == auth.host_os_username()
    finally:
        agent_sessions_mod.list_agent_sessions = orig
        if orig_moss_user is not None:
            os.environ["MOSS_USER"] = orig_moss_user
        if orig_def_user is not None:
            os.environ["MOSS_DEFAULT_USER"] = orig_def_user


def test_new_user_onboarding_and_system_vs_isolated_config_mode(tmp_path, monkeypatch):
    _isolate_secrets(tmp_path, monkeypatch)
    fake_home = tmp_path / "host_home"
    (fake_home / ".claude").mkdir(parents=True)
    native_claude_settings = fake_home / ".claude" / "settings.json"
    native_claude_settings.write_text(json.dumps({"model": "claude-native-opus"}), encoding="utf-8")
    (fake_home / ".codex").mkdir(parents=True)
    native_codex_cfg = fake_home / ".codex" / "config.toml"
    native_codex_cfg.write_text('model = "gpt-native"\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))

    # 1. Brand-new user logs in without SK -> defaults to system mode immediately.
    login_req = _make_request("/api/auth/login", method="POST")
    login_resp = asyncio.run(auth_api.login(auth_api.LoginBody(username="newbie"), login_req))
    login_data = json.loads(login_resp.body)
    assert login_data["ok"] is True
    assert login_data["user"]["username"] == "newbie"
    assert login_data["user"]["config_mode"] == "system"
    assert login_data["user"]["config_mode_chosen"] is False
    assert login_data["user"]["needs_config_choice"] is False

    newbie_headers = [
        (b"x-moss-username", b"newbie"),
        (b"x-moss-user-id", b"user:newbie"),
    ]

    # Before choosing anything, system mode works out of the box and readiness reports unconfigured isolated keys.
    cfg_get = asyncio.run(
        settings_api.get_config_mode(
            _make_request("/api/settings/config-mode", method="GET", headers=newbie_headers),
        )
    )
    cfg_data = json.loads(cfg_get.body)
    assert cfg_data["config_mode"] == "system"
    assert cfg_data["isolated_readiness"]["claude"] == {"requires_api_key": True, "configured": False}
    assert cfg_data["isolated_readiness"]["agy"] == {"requires_api_key": False, "configured": False}

    # 2. User explicitly confirms "使用系统现有配置" (mode = "system").
    set_resp = asyncio.run(
        settings_api.update_config_mode(
            settings_api.ConfigModeBody(mode="system"),
            _make_request("/api/settings/config-mode", method="POST", headers=newbie_headers),
        )
    )
    set_data = json.loads(set_resp.body)
    assert set_resp.status_code == 200
    assert set_data["ok"] is True
    assert set_data["config_mode"] == "system"
    assert set_data["config_mode_chosen"] is True
    assert set_data["needs_config_choice"] is False
    assert set_data["system_paths"]["claude"]["exists"] is True
    assert set_data["system_paths"]["codex"]["exists"] is True

    # Credentials check passes in system mode without isolated secrets.enc keys.
    assert agent_secrets.owner_has_credentials("user:newbie", "claude") is True
    assert agent_secrets.owner_has_credentials("user:newbie", "codex") is True
    assert agent_secrets.owner_has_credentials("user:newbie", "pi") is True

    # owner_harness_home resolves to native system directories, not agent_homes.
    assert agent_secrets.owner_harness_home("user:newbie", "claude") == str(fake_home / ".claude")
    assert agent_secrets.owner_harness_home("user:newbie", "codex") == str(fake_home / ".codex")
    assert agent_secrets.owner_harness_home("user:newbie", "agy") == str(fake_home)

    # launch_env in system mode never redirects home vars and never mutates native files.
    claude_env = agent_secrets.launch_env("user:newbie", "claude", str(tmp_path))
    assert claude_env["MOSS_CONFIG_MODE"] == "system"
    assert "CLAUDE_CONFIG_DIR" not in claude_env
    assert "ANTHROPIC_CONFIG_DIR" not in claude_env
    assert os.path.isfile(claude_env["MOSS_CLAUDE_SETTINGS_OVERLAY"])
    assert os.path.isfile(claude_env["MOSS_CLAUDE_MCP_OVERLAY"])
    assert json.loads(native_claude_settings.read_text(encoding="utf-8")) == {"model": "claude-native-opus"}

    for h in ("codex", "pi", "agy", "hermes"):
        henv = agent_secrets.launch_env("user:newbie", h, str(tmp_path))
        assert henv == {"MOSS_CONFIG_MODE": "system"}
    assert native_codex_cfg.read_text(encoding="utf-8") == 'model = "gpt-native"\n'

    # Headless launchers actively strip inherited agent_homes vars from ~/.moss/env.sh!
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "moss" / "agent_homes" / "hijack" / "claude"))
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "moss" / "agent_homes" / "hijack" / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "moss" / "agent_homes" / "hijack" / "codex"))
    monkeypatch.setenv("CODEX_CONFIG_DIR", str(tmp_path / "moss" / "agent_homes" / "hijack" / "codex"))

    hl_claude_env = claude_headless._exec_env("user:newbie", str(tmp_path))
    assert "CLAUDE_CONFIG_DIR" not in hl_claude_env
    assert "ANTHROPIC_CONFIG_DIR" not in hl_claude_env

    hl_codex_env = codex_headless._exec_env("user:newbie", str(tmp_path))
    assert "CODEX_HOME" not in hl_codex_env
    assert "CODEX_CONFIG_DIR" not in hl_codex_env

    # 3. Switching to "isolated" restores per-user agent_homes isolation.
    iso_resp = asyncio.run(
        settings_api.update_config_mode(
            settings_api.ConfigModeBody(mode="isolated"),
            _make_request("/api/settings/config-mode", method="POST", headers=newbie_headers),
        )
    )
    assert json.loads(iso_resp.body)["config_mode"] == "isolated"
    iso_claude_env = agent_secrets.launch_env("user:newbie", "claude", str(tmp_path))
    assert iso_claude_env["CLAUDE_CONFIG_DIR"].startswith(str(tmp_path / "moss" / "agent_homes"))


def test_tmux_claude_launch_in_system_mode_uses_additive_overlay_and_strips_agent_homes(tmp_path, monkeypatch):
    _isolate_secrets(tmp_path, monkeypatch)
    fake_home = tmp_path / "host_home"
    (fake_home / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("ANTHROPIC_MODEL", "should-not-override-native-model")
    agent_secrets.set_owner_config_mode("user:newbie", "system", chosen=True)

    captured_launcher = {}
    tmux_calls = []

    def fake_run(cmd, *args, **kwargs):
        tmux_calls.append(cmd)
        res = MagicMock()
        res.returncode = 0
        res.stdout = "bash\n"
        res.stderr = ""
        return res

    def fake_write_launcher(name, setup_parts, agent_cmd):
        captured_launcher["setup_parts"] = list(setup_parts)
        captured_launcher["agent_cmd"] = agent_cmd
        return str(tmp_path / "launcher.sh")

    monkeypatch.setattr(session_manager.subprocess, "run", fake_run)
    monkeypatch.setattr(session_manager.time, "sleep", lambda *_: None)
    monkeypatch.setattr(session_manager, "_write_tmux_launcher", fake_write_launcher)
    monkeypatch.setattr(session_manager, "_auto_trust_workspace", lambda *_: None)
    monkeypatch.setattr("moss.paths.find_claude_bin", lambda: "/usr/local/bin/claude")
    monkeypatch.setattr(session_manager.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)

    res = session_manager.create_tmux_session(
        "sys-claude-test",
        str(tmp_path),
        agent_type="claude",
        owner_user_id="user:newbie",
        owner_username="newbie",
    )
    assert res["success"] is True
    agent_cmd = captured_launcher["agent_cmd"]
    setup_joined = "\n".join(captured_launcher["setup_parts"])

    # Additive --settings and --mcp-config without --strict-mcp-config, and no parent ANTHROPIC_MODEL forced.
    assert "--settings " in agent_cmd
    assert "--mcp-config " in agent_cmd
    assert "--strict-mcp-config" not in agent_cmd
    assert "should-not-override-native-model" not in agent_cmd
    # Setup strips inherited agent_homes isolation variables.
    assert "unset CLAUDE_CONFIG_DIR" in setup_joined
    assert any(cmd[:4] == ["tmux", "set-environment", "-t", "sys-claude-test"] and "-u" in cmd for cmd in tmux_calls)


def test_frontend_config_mode_modal_and_script_syntax():
    import re
    import subprocess
    import tempfile

    html_path = REPO_ROOT / "moss" / "static" / "index.html"
    html = html_path.read_text(encoding="utf-8")

    assert "configModePrompt.open" in html
    assert "applyOwnerConfigMode('system', { fromPrompt: true })" in html
    assert "openIsolatedWizard({ fromPrompt: true })" in html
    assert "requestIsolatedMode()" in html
    assert "const ownerConfigMode = ref('system');" in html
    assert "isolatedWizard.step === 'select'" in html
    assert "isolatedWizard.step === 'configure'" in html
    assert "isolatedWizard.step === 'confirm'" in html
    assert "wizardConfirmAndEnable" in html
    assert "resetToDefaultUser" in html
    assert "/api/settings/config-mode" in html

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
