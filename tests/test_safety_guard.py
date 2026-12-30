"""Tests for MOSS unified cross-harness command safety guard and installer."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_SCRIPT = REPO_ROOT / "scripts" / "safety" / "moss_command_guard.py"
INSTALLER_SCRIPT = REPO_ROOT / "scripts" / "install_safety.py"

sys.path.insert(0, str(REPO_ROOT / "scripts" / "safety"))
import moss_command_guard as guard  # noqa: E402


# ---------------------------------------------------------------------------
# Core evaluation tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "cmd",
    [
        "rm /tmp/foo.txt",
        "rm -rf /tmp/moss_test_dir",
        "rm --recursive --force /tmp/a/b /tmp/c",
        "rm -f /tmp/a && rm -rf /tmp/b",
    ],
)
def test_tmp_only_rm_is_allowed(cmd):
    decision, _msg, _key = guard.evaluate(cmd)
    assert decision == "allow_tmp"


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf /tmp",
        "rm -rf /tmp/",
        "rm -rf /tmp/*",
        "rm -rf /tmp/../etc/passwd",
        "rm -rf ./build",
        "rm --recursive --force /home/user/data",
        "rm -Rf /var/log/app",
        "env FOO=1 rm -rf ./dir",
        "nohup rm -rf ./dir",
        "bash -c 'rm -rf ./dir'",
        "bash -euo pipefail -c 'rm -rf ./dir'",
        "sh -lc \"echo hi && rm -rf ./dir\"",
        "echo $(rm -rf ./dir)",
        'echo "$(rm -rf ./dir)"',
        "rm -rf $HOME/tmp",
        "git push",
        "git push origin main",
        "git -C /some/repo push origin main",
        "git clean -fd",
        "git -C /some/repo clean -xdf",
        "git reset --hard HEAD~1",
        "git -C /some/repo reset --ha",
        "sudo ls",
        "env PATH=/usr/bin sudo rm /tmp/x",
        "bash -c 'sudo apt update'",
    ],
)
def test_destructive_commands_are_blocked(cmd):
    decision, msg, _key = guard.evaluate(cmd, cwd="/home/user/project")
    assert decision == "block", f"Expected block for {cmd!r}, got {decision!r}"
    assert msg


@pytest.mark.parametrize(
    "cmd",
    [
        "rm ./foo.txt",
        "rm -r ./old_dir",
        "rm -f ./bar.txt",
        "kill 12345",
        "pkill -f vite",
        "killall node",
        "bash -c 'pkill uvicorn'",
    ],
)
def test_sensitive_commands_require_approval(cmd):
    decision, msg, _key = guard.evaluate(cmd, cwd="/home/user/project")
    assert decision == "approve", f"Expected approve for {cmd!r}, got {decision!r}"
    assert msg


@pytest.mark.parametrize(
    "cmd",
    [
        "ls -la",
        "git status",
        'git commit -m "block rm -rf, git push, and sudo"',
        "echo 'git reset --hard is dangerous'",
        "echo '$(rm -rf ./should_not_trigger)'",
        "pytest -q tests/",
        "grep -rn 'sudo' docs/",
        "python3 -c 'print(1 + 1)'",
    ],
)
def test_benign_commands_and_quoted_strings_are_noop(cmd):
    decision, _msg, _key = guard.evaluate(cmd)
    assert decision == "noop", f"False positive for {cmd!r}: {decision!r}"


# ---------------------------------------------------------------------------
# Subprocess protocol tests across all 4 harnesses
# ---------------------------------------------------------------------------

def _run_guard(harness: str, payload: dict) -> tuple[int, str]:
    res = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT), "--harness", harness],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=10,
    )
    return res.returncode, res.stdout.strip()


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_claude_and_codex_hook_protocol(harness):
    rc, out = _run_guard(harness, {"tool_input": {"command": "rm -rf ./src"}})
    assert rc == 0
    data = json.loads(out)["hookSpecificOutput"]
    assert data["hookEventName"] == "PreToolUse"
    assert data["permissionDecision"] == "deny"

    rc, out = _run_guard(harness, {"tool_input": {"command": "rm ./foo.txt"}})
    assert rc == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "ask"

    rc, out = _run_guard(harness, {"tool_input": {"command": "rm -rf /tmp/ok"}})
    assert rc == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "allow"

    rc, out = _run_guard(harness, {"tool_input": {"command": "git status"}})
    assert rc == 0
    assert out == ""


def test_agy_hook_protocol():
    rc, out = _run_guard("agy", {"toolCall": {"args": {"CommandLine": "git -C /repo push"}}})
    assert rc == 0
    assert json.loads(out)["decision"] == "deny"

    rc, out = _run_guard("agy", {"toolCall": {"args": {"CommandLine": "rm -rf /tmp/cache"}}})
    assert rc == 0
    assert json.loads(out)["decision"] == "allow"

    rc, out = _run_guard("agy", {"toolCall": {"args": {"CommandLine": "rm ./notes.txt"}}})
    assert rc == 0
    assert json.loads(out) == {}

    rc, out = _run_guard("agy", {"toolCall": {"args": {"CommandLine": "pytest"}}})
    assert rc == 0
    assert json.loads(out) == {}


def test_hermes_hook_protocol():
    rc, out = _run_guard("hermes", {"tool_input": {"command": "sudo rm -rf /"}})
    assert rc == 0
    assert json.loads(out)["action"] == "block"

    rc, out = _run_guard("hermes", {"tool_input": {"command": "pkill python"}})
    assert rc == 0
    data = json.loads(out)
    assert data["action"] == "approve"
    assert data["rule_key"] == "kill_process"

    rc, out = _run_guard("hermes", {"tool_input": {"command": "rm -rf /tmp/ok"}})
    assert rc == 0
    assert json.loads(out) == {}


# ---------------------------------------------------------------------------
# Installer tests (dry-run, merge + preserve user config, idempotency, uninstall)
# ---------------------------------------------------------------------------

def _run_installer(*extra_args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(INSTALLER_SCRIPT), *extra_args],
        capture_output=True,
        text=True,
        timeout=15,
    )


def test_installer_dry_run_makes_no_changes(tmp_path: Path):
    res = _run_installer("--harness", "all", "--home", str(tmp_path), "--dry-run")
    assert res.returncode == 0, res.stderr
    assert "[dry-run]" in res.stdout
    assert not (tmp_path / ".moss").exists()
    assert not (tmp_path / ".claude").exists()
    assert not (tmp_path / ".codex").exists()
    assert not (tmp_path / ".gemini").exists()
    assert not (tmp_path / ".hermes").exists()


def test_installer_merge_preserves_user_config_and_is_idempotent_and_reversible(tmp_path: Path):
    # Pre-seed existing user configs with custom keys, comments, and unrelated hooks
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "model": "claude-custom",
                "env": {"CUSTOM_VAR": "keep-me"},
                "permissions": {"allow": ["Bash(my-tool:*)"]},
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/local/bin/user_hook"}]}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        "# User codex comment\nmodel = \"o3\"\n\n[model_providers.custom]\nbase_url = \"http://example.local\"\n",
        encoding="utf-8",
    )

    (tmp_path / ".hermes").mkdir()
    (tmp_path / ".hermes" / "config.yaml").write_text(
        "# Hermes user comment\nmodel:\n  default: test-model\nhooks:\n  pre_llm_call:\n    - command: \"echo keep\"\n      timeout: 5\n",
        encoding="utf-8",
    )

    # 1. Install
    res1 = _run_installer("--harness", "all", "--home", str(tmp_path))
    assert res1.returncode == 0, res1.stderr

    guard_dst = tmp_path / ".moss" / "safety" / "moss_command_guard.py"
    assert guard_dst.is_file()

    # Claude preserved user settings + added rules & hook + backup created
    claude_cfg = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert claude_cfg["model"] == "claude-custom"
    assert claude_cfg["env"]["CUSTOM_VAR"] == "keep-me"
    assert "Bash(my-tool:*)" in claude_cfg["permissions"]["allow"]
    assert "Bash(git push:*)" in claude_cfg["permissions"]["deny"]
    bash_cmds = [h["command"] for g in claude_cfg["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert "/usr/local/bin/user_hook" in bash_cmds
    assert any("moss_command_guard.py --harness claude" in c for c in bash_cmds)
    assert list((tmp_path / ".claude").glob("settings.json.moss-safety-bak-*"))

    # Codex preserved comments & section + added top-level keys + hooks.json
    codex_toml = (tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "# User codex comment" in codex_toml
    assert "[model_providers.custom]" in codex_toml
    assert 'sandbox_mode = "workspace-write"' in codex_toml
    assert 'approval_policy = "on-request"' in codex_toml
    assert 'approvals_reviewer = "auto_review"' in codex_toml
    codex_hooks = json.loads((tmp_path / ".codex" / "hooks.json").read_text(encoding="utf-8"))
    codex_cmds = [h["command"] for g in codex_hooks["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert any("moss_command_guard.py --harness codex" in c for c in codex_cmds)

    # AGY settings + hooks.json
    agy_cfg = json.loads((tmp_path / ".gemini" / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
    assert "command(git push)" in agy_cfg["permissions"]["deny"]
    assert "command(rm)" in agy_cfg["permissions"]["ask"]
    agy_hooks = json.loads((tmp_path / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
    assert "moss-safety-guard" in agy_hooks

    # Hermes preserved user comments & pre_llm_call + added approvals, allowlist, pre_tool_call
    hermes_yaml = (tmp_path / ".hermes" / "config.yaml").read_text(encoding="utf-8")
    assert "# Hermes user comment" in hermes_yaml
    assert 'command: "echo keep"' in hermes_yaml
    assert "git reset --hard" in hermes_yaml
    assert "moss_command_guard.py --harness hermes" in hermes_yaml

    # 2. Idempotent second install
    res2 = _run_installer("--harness", "all", "--home", str(tmp_path), "--no-backup")
    assert res2.returncode == 0, res2.stderr
    assert "already up to date" in res2.stdout
    # No duplicate guard hooks
    claude_cfg2 = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    bash_cmds2 = [h["command"] for g in claude_cfg2["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert sum("moss_command_guard.py" in c for c in bash_cmds2) == 1

    # 3. Uninstall removes guard hooks & binary without touching user hooks
    res3 = _run_installer("--harness", "all", "--home", str(tmp_path), "--uninstall", "--no-backup")
    assert res3.returncode == 0, res3.stderr
    assert not guard_dst.exists()

    claude_cfg3 = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    bash_cmds3 = [h["command"] for g in claude_cfg3["hooks"]["PreToolUse"] for h in g["hooks"]]
    assert "/usr/local/bin/user_hook" in bash_cmds3
    assert not any("moss_command_guard.py" in c for c in bash_cmds3)

    agy_hooks3 = json.loads((tmp_path / ".gemini" / "config" / "hooks.json").read_text(encoding="utf-8"))
    assert "moss-safety-guard" not in agy_hooks3

    hermes_yaml3 = (tmp_path / ".hermes" / "config.yaml").read_text(encoding="utf-8")
    assert 'command: "echo keep"' in hermes_yaml3
    assert "moss_command_guard.py" not in hermes_yaml3
    import yaml

    parsed3 = yaml.safe_load(hermes_yaml3)
    assert "pre_tool_call" not in parsed3["hooks"]
    assert parsed3["hooks"]["pre_llm_call"][0]["command"] == "echo keep"


def test_installer_handles_inline_empty_yaml_and_spaces_in_home(tmp_path: Path):
    import yaml

    spaced_home = tmp_path / "Jane Doe"
    (spaced_home / ".hermes").mkdir(parents=True)
    (spaced_home / ".hermes" / "config.yaml").write_text(
        "# inline empties\napprovals: {}\ncommand_allowlist: []\nhooks: {}\n",
        encoding="utf-8",
    )

    res = _run_installer("--harness", "hermes,claude", "--home", str(spaced_home), "--no-backup")
    assert res.returncode == 0, res.stderr

    # Valid YAML with no duplicate keys and proper quoting for spaced path
    parsed = yaml.safe_load((spaced_home / ".hermes" / "config.yaml").read_text(encoding="utf-8"))
    assert "git push" in parsed["approvals"]["deny"]
    assert "recursive delete" in parsed["command_allowlist"]
    assert len(parsed["hooks"]["pre_tool_call"]) == 1
    assert "'/tmp/" in parsed["hooks"]["pre_tool_call"][0]["command"] or "Jane Doe" in parsed["hooks"]["pre_tool_call"][0]["command"]

    # Uninstall cleans up empty pre_tool_call and hooks blocks cleanly
    res2 = _run_installer("--harness", "hermes", "--home", str(spaced_home), "--uninstall", "--no-backup")
    assert res2.returncode == 0, res2.stderr
    parsed2 = yaml.safe_load((spaced_home / ".hermes" / "config.yaml").read_text(encoding="utf-8"))
    assert "hooks" not in parsed2
