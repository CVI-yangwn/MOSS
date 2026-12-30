import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_setup_codex_honors_codex_home(tmp_path):
    home = tmp_path / "home"
    codex_home = tmp_path / "moss" / "agent_homes" / "bootstrap" / "codex"
    moss_home = tmp_path / "moss"
    env = {
        **os.environ,
        "HOME": str(home),
        "MOSS_HOME": str(moss_home),
        "CODEX_HOME": str(codex_home),
        "CODEX_BASE_URL": "https://codex.example/v1",
        "CODEX_API_KEY": "sk-test",
    }

    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "setup_codex.py"), "--force"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert (codex_home / "config.toml").is_file()
    assert json.loads((codex_home / "auth.json").read_text(encoding="utf-8")) == {"OPENAI_API_KEY": "sk-test"}
    assert not (home / ".codex").exists()


def test_sync_skill_dirs_requires_explicit_targets(tmp_path):
    home = tmp_path / "home"
    env = {**os.environ, "HOME": str(home)}
    env.pop("MOSS_SKILL_SYMLINK_DIRS", None)

    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "sync_skill_dirs.sh")],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0
    assert "skipping" in result.stdout
    assert not (home / ".claude").exists()
    assert not (home / ".codex").exists()


def test_sync_skill_dirs_writes_only_configured_dirs(tmp_path):
    home = tmp_path / "home"
    skills_dir = tmp_path / "configured-skills"
    env = {
        **os.environ,
        "HOME": str(home),
        "MOSS_SKILL_SYMLINK_DIRS": str(skills_dir),
    }

    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "sync_skill_dirs.sh")],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert (skills_dir / "moss-awareness" / "SKILL.md").is_file()
    assert not (home / ".claude").exists()
    assert not (home / ".codex").exists()


def test_restart_script_never_installs_or_fetches_code():
    script = (ROOT / "scripts" / "restart_moss.sh").read_text(encoding="utf-8")

    assert "pip install" not in script
    assert "ensurepip" not in script
    assert "ensure_pi.sh" not in script
    assert "git submodule" not in script


def test_bootstrap_codex_wrapper_pins_executable_and_updates_path_without_claude(tmp_path):
    home = tmp_path / "home"
    tool_home = tmp_path / "tools"
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    codex = fake_bin / "codex"
    codex.write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo test\n")
    codex.chmod(0o755)
    owner_digest = hashlib.sha256(b"user:alice").hexdigest()[:12]
    owner_home = tmp_path / "homes" / f"user_alice-{owner_digest}"
    env = {
        **os.environ, "HOME": str(home), "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "MOSS_HOME": str(tmp_path / "moss"), "MOSS_TOOL_HOME": str(tool_home),
        "MOSS_AGENT_HOMES_DIR": str(tmp_path / "homes"), "MOSS_OWNER": "alice",
        "MOSS_BOOTSTRAP_CLI_HOME": str(owner_home), "CODEX_HOME": str(owner_home / "codex"),
        "MOSS_HARNESSES": "codex", "MOSS_SKIP_INSTALL": "1", "MOSS_SKIP_START": "1",
        "APP_PYTHON": sys.executable,
    }
    home.mkdir()

    result = subprocess.run(["bash", str(ROOT / "scripts" / "bootstrap.sh")], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)

    assert result.returncode == 0, result.stderr
    wrapper = tool_home / "bin" / "codex-alice"
    assert wrapper.is_file()
    wrapper_text = wrapper.read_text()
    assert "exec /" in wrapper_text
    assert 'codex "$@"' in wrapper_text
    assert 'exec codex "$@"' not in wrapper_text
    owner_skills = owner_home / "codex" / "skills"
    assert f"MOSS_SKILL_SYMLINK_DIRS={owner_skills}" in wrapper_text
    assert "sync_skill_dirs.sh >/dev/null || true" in wrapper_text
    assert "MOSS_ENABLE_GLOBAL_SKILL_SYNC" not in wrapper_text
    assert f"export PATH={tool_home / 'bin'}:$PATH" in (home / ".bashrc").read_text()
