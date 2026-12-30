"""Regression tests for tmux launcher ~/.bashrc sourcing and proxy preservation."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

from starlette.requests import Request

from moss import session_manager as sm
from moss.agent_bridge import builtin
from moss.agent_bridge.base import AgentSessionCreate
from moss.api import sessions as sessions_api


REPO_ROOT = Path(__file__).resolve().parent.parent


def _has_proxy_unset(setup_parts: list[str]) -> bool:
    joined = "\n".join(setup_parts)
    return any(
        token in joined
        for token in (
            "unset http_proxy",
            "unset https_proxy",
            "unset HTTP_PROXY",
            "unset HTTPS_PROXY",
        )
    )


def test_create_tmux_session_sources_bashrc_and_preserves_proxy_end_to_end(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    out_file = tmp_path / "env_dump.txt"

    (home / ".bashrc").write_text(
        "export http_proxy='http://from-bashrc:8080'\n"
        "export https_proxy='http://from-bashrc:8443'\n"
        "export HTTP_PROXY='http://from-bashrc:8080'\n"
        "export HTTPS_PROXY='http://from-bashrc:8443'\n"
        "export BASHRC_MARKER='loaded-from-bashrc'\n",
        encoding="utf-8",
    )

    fake_claude = tmp_path / "claude"
    fake_claude.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s|%s|%s|%s|%s\\n' \"$http_proxy\" \"$https_proxy\" \"$HTTP_PROXY\" \"$HTTPS_PROXY\" \"$BASHRC_MARKER\" > '{out_file}'\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setenv("MOSS_HOME", str(tmp_path / "moss"))
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)

    monkeypatch.setattr(sm.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    import moss.paths as paths
    monkeypatch.setattr(paths, "find_claude_bin", lambda: str(fake_claude))
    monkeypatch.setattr(sm.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sm, "_auto_trust_workspace", lambda _name: None)
    monkeypatch.setattr(sm, "launch_env", lambda *a: {"MOSS_CONFIG_MODE": "system"})
    real_subprocess_run = subprocess.run
    monkeypatch.setattr(
        sm.subprocess,
        "run",
        lambda args, **kw: SimpleNamespace(returncode=0, stdout="zsh\n" if "display-message" in args else "", stderr=""),
    )

    captured: dict[str, object] = {}
    real_write = sm._write_tmux_launcher

    def spy_write(name, setup_parts, agent_cmd):
        captured["setup_parts"] = list(setup_parts)
        path = real_write(name, setup_parts, agent_cmd)
        captured["launcher_path"] = path
        return path

    monkeypatch.setattr(sm, "_write_tmux_launcher", spy_write)

    res = sm.create_tmux_session("bashrc-test", str(work_dir), agent_type="claude", owner_user_id="user:test")
    assert res["success"] is True

    setup_parts = captured["setup_parts"]
    assert isinstance(setup_parts, list)
    assert any(f"source '{home / '.bashrc'}'" in part for part in setup_parts), setup_parts
    assert not _has_proxy_unset(setup_parts), setup_parts

    # Actually run the generated launcher under bash to verify .bashrc proxy vars survive.
    launcher_path = captured["launcher_path"]
    assert isinstance(launcher_path, str) and os.path.isfile(launcher_path)
    proc = real_subprocess_run(
        ["bash", launcher_path],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_file.read_text(encoding="utf-8").strip() == (
        "http://from-bashrc:8080|http://from-bashrc:8443|http://from-bashrc:8080|http://from-bashrc:8443|loaded-from-bashrc"
    )


def test_tmux_tree_new_window_agy_and_hermes_source_bashrc_and_keep_proxy(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MOSS_HOME", str(tmp_path / "state"))

    agy_bin = tmp_path / "agy"
    agy_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    agy_bin.chmod(0o755)
    hermes_bin = tmp_path / "hermes"
    hermes_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    hermes_bin.chmod(0o755)

    monkeypatch.setenv("MOSS_AGY_BIN", str(agy_bin))
    monkeypatch.setenv("MOSS_HERMES_BIN", str(hermes_bin))
    monkeypatch.setattr(sessions_api, "current_user", lambda req: SimpleNamespace(user_id="user:alice", username="alice"))
    monkeypatch.setattr(sessions_api, "audit_lifecycle", lambda *a, **kw: None)
    monkeypatch.setattr(
        sessions_api.subprocess,
        "run",
        lambda args, **kw: subprocess.CompletedProcess(
            args, 0, stdout="7\t@70\t%71" if "new-window" in args else "", stderr=""
        ),
    )

    for command, fake_env in (
        ("agy", {"MOSS_AGY_HOME": str(tmp_path / "owner-agy")}),
        ("hermes", {"MOSS_HERMES_MODEL": "gemini-4-neon"}),
    ):
        launchers = []
        monkeypatch.setattr(sessions_api, "launch_env", lambda *_a, _e=fake_env: dict(_e))
        monkeypatch.setattr(
            sm,
            "_write_tmux_launcher",
            lambda name, setup, cmd, _l=launchers: _l.append(list(setup)) or str(tmp_path / f"{command}.sh"),
        )

        body = json.dumps({"cwd": str(tmp_path), "command": command}).encode()

        async def receive(_body=body):
            return {"type": "http.request", "body": _body}

        req = Request({"type": "http", "headers": [], "query_string": b""}, receive)
        resp = asyncio.run(sessions_api.tmux_tree_new_window("mixed", req))
        assert resp.status_code == 200
        setup_parts = launchers[0]
        assert any(f"source '{home / '.bashrc'}'" in part for part in setup_parts), (command, setup_parts)
        assert not _has_proxy_unset(setup_parts), (command, setup_parts)


def test_start_claude_tmux_script_sources_bashrc_without_unsetting_proxy():
    text = (REPO_ROOT / "moss" / "start_claude_tmux.sh").read_text(encoding="utf-8")
    assert "source '${REAL_HOME}/.bashrc'" in text
    assert "unset http_proxy" not in text
