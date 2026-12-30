"""The per-source model defaults must survive the trip to Claude Code.

A `claude-<user> -P <source>` launch has to end up running with THAT source's
models. Exporting them is not enough: the on-disk settings.json pins the same
ANTHROPIC_MODEL keys and outranks the process env, so the launcher hands the
choice over as a `--settings` overlay instead. These tests pin that overlay
down, including the parts that must NOT be lost (permissions) and the source
that has no env at all (no overlay, so settings.json stays in charge).
"""
import json
import os
import stat
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "scripts" / "claude_provider_launcher.sh"

EB = "http://ebill.example"
EB_REAL_HOST = "http://ebill.baidu-int.com"


def _cfg(tmp_path, profiles, default="alpha", settings=None):
    cfg = tmp_path / "claude"
    cfg.mkdir()
    (cfg / "providers.json").write_text(
        json.dumps({"default": default, "profiles": profiles}), encoding="utf-8"
    )
    if settings is not None:
        (cfg / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    return cfg


def _fake_claude(tmp_path):
    """Stand in for the CLI: report argv, and echo the --settings overlay back."""
    binp = tmp_path / "fake-claude"
    binp.write_text(
        "#!/bin/bash\n"
        'echo "ARGV: $*"\n'
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "--settings" ]; then cat "$2"; fi\n'
        "  shift\n"
        "done\n",
        encoding="utf-8",
    )
    binp.chmod(binp.stat().st_mode | stat.S_IEXEC)
    return binp


def _launch(cfg, fake_bin, profile, args=None):
    env = {
        **os.environ,
        "CLAUDE_CONFIG_DIR": str(cfg),
        "MOSS_CLAUDE_BIN": str(fake_bin),
        "MOSS_PROVIDER_BASE_URL": EB,
    }
    cmd = ["bash", str(LAUNCHER)]
    if profile:
        cmd += ["-P", profile]
    cmd += args or ["--version"]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)


def test_model_release_aliases_expand_without_extra_provider(tmp_path):
    cfg = _cfg(
        tmp_path,
        {"alpha": {"base_url": EB, "api_key": "sk-a", "model": ""}},
        settings={"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5"}},
    )
    fake = _fake_claude(tmp_path)

    res = _launch(cfg, fake, "alpha", ["--model", "opus4.8", "hello"])

    assert res.returncode == 0, res.stderr
    assert "--model claude-opus-4-8 hello" in res.stdout
    assert "claude-opus-5-5" not in res.stdout.splitlines()[0]


def test_profile_env_becomes_settings_overlay(tmp_path):
    cfg = _cfg(
        tmp_path,
        {
            "alpha": {"base_url": EB, "api_key": "sk-alpha", "model": "",
                      "env": {"ANTHROPIC_MODEL": "claude-sonnet-5"}},
        },
        settings={"env": {"ANTHROPIC_MODEL": "stale-name", "ANTHROPIC_BASE_URL": EB},
                  "permissions": {"defaultMode": "dontAsk"}},
    )
    fake = _fake_claude(tmp_path)
    res = _launch(cfg, fake, "alpha")

    assert res.returncode == 0, res.stderr
    assert "--settings" in res.stdout
    overlay = json.loads(res.stdout.split("ARGV:", 1)[1].split("\n", 1)[1])
    # the source's model wins over the stale one pinned in settings.json
    assert overlay["env"]["ANTHROPIC_MODEL"] == "claude-sonnet-5"
    # everything else in settings.json survives, whether the CLI merges or replaces
    assert overlay["permissions"] == {"defaultMode": "dontAsk"}
    assert overlay["env"]["ANTHROPIC_BASE_URL"] == EB


def test_profile_with_verified_context_window_marks_model_as_1m(tmp_path):
    cfg = _cfg(
        tmp_path,
        {"alpha": {"base_url": EB_REAL_HOST, "api_key": "sk-a", "model": "",
                   "context_window": "1000000",
                   "env": {"ANTHROPIC_MODEL": "claude-sonnet-5-5"}}},
        settings={"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5",
                          "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5"}},
    )
    fake = _fake_claude(tmp_path)

    res = _launch(cfg, fake, "alpha")

    overlay = json.loads(res.stdout.split("ARGV:", 1)[1].split("\n", 1)[1])
    assert overlay["env"]["ANTHROPIC_MODEL"] == "claude-sonnet-5-5[1m]"
    assert overlay["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-opus-5-5[1m]"
    assert overlay["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-5-5[1m]"


def test_verified_window_without_profile_env_overlays_settings_from_other_cwd(tmp_path):
    cfg = _cfg(
        tmp_path,
        {"alpha": {"base_url": EB, "context_window": "1000000"}},
        settings={"env": {"ANTHROPIC_MODEL": "claude-verified-model",
                          "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-verified-opus"},
                  "permissions": {"defaultMode": "dontAsk"}},
    )
    fake = _fake_claude(tmp_path)
    elsewhere = tmp_path / "another-repo"
    elsewhere.mkdir()
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg), "MOSS_CLAUDE_BIN": str(fake)}
    result = subprocess.run(["bash", str(LAUNCHER), "-P", "alpha", "--version"],
                            cwd=elsewhere, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    overlay = json.loads(result.stdout.split("ARGV:", 1)[1].split("\n", 1)[1])
    assert overlay["env"]["ANTHROPIC_MODEL"] == "claude-verified-model[1m]"
    assert overlay["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-verified-opus[1m]"
    assert overlay["permissions"] == {"defaultMode": "dontAsk"}


def test_token_overlay_disables_helper_without_mutating_owner_settings(tmp_path):
    original = {"apiKeyHelper": "/owner/key-helper.sh", "env": {"ANTHROPIC_AUTH_TOKEN": "stale"}}
    cfg = _cfg(tmp_path, {"alpha": {"base_url": EB, "api_key": "profile-token"}}, settings=original)
    result = _launch(cfg, _fake_claude(tmp_path), "alpha")
    overlay = json.loads(result.stdout.split("ARGV:", 1)[1].split("\n", 1)[1])
    assert overlay["apiKeyHelper"] == ""
    assert json.loads((cfg / "settings.json").read_text()) == original


def test_launcher_bounds_user_mcp_registry_by_default(tmp_path):
    cfg = _cfg(tmp_path, {"alpha": {"base_url": EB, "api_key": "sk-a"}}, settings={"env": {}})
    (cfg / "moss-managed-mcp.json").write_text(json.dumps({"mcpServers": {"moss": {"url": "http://localhost/mcp"}}}))
    fake = _fake_claude(tmp_path)

    res = _launch(cfg, fake, "alpha")

    assert "--strict-mcp-config" in res.stdout
    assert f"--mcp-config {cfg / 'moss-managed-mcp.json'}" in res.stdout

    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(cfg), "MOSS_CLAUDE_BIN": str(fake),
           "MOSS_PROVIDER_BASE_URL": EB, "MOSS_CLAUDE_LOAD_ALL_USER_MCP": "1"}
    full = subprocess.run(["bash", str(LAUNCHER), "-P", "alpha", "--version"], env=env,
                          capture_output=True, text=True, timeout=30)
    assert "--strict-mcp-config" not in full.stdout


def test_two_sources_get_different_overlays(tmp_path):
    cfg = _cfg(
        tmp_path,
        {
            "alpha": {"base_url": EB, "api_key": "sk-a", "model": "",
                      "env": {"ANTHROPIC_MODEL": "claude-sonnet-5"}},
            "beta": {"base_url": EB, "api_key": "sk-b", "model": "",
                     "env": {"ANTHROPIC_MODEL": "claude-opus-4-8"}},
        },
        settings={"env": {"ANTHROPIC_MODEL": "claude-sonnet-5"}},
    )
    fake = _fake_claude(tmp_path)

    alpha = _launch(cfg, fake, "alpha")
    beta = _launch(cfg, fake, "beta")

    assert json.loads(alpha.stdout.split("ARGV:", 1)[1].split("\n", 1)[1])["env"]["ANTHROPIC_MODEL"] == "claude-sonnet-5"
    assert json.loads(beta.stdout.split("ARGV:", 1)[1].split("\n", 1)[1])["env"]["ANTHROPIC_MODEL"] == "claude-opus-4-8"
    # separate overlay files, so concurrent terminals do not stomp each other
    assert "sk-a" not in beta.stdout and "sk-b" not in alpha.stdout


def test_profile_without_env_leaves_settings_alone(tmp_path):
    cfg = _cfg(
        tmp_path,
        {"alpha": {"base_url": EB, "api_key": "sk-a", "model": ""}},
        settings={"env": {"ANTHROPIC_MODEL": "from-settings"}},
    )
    fake = _fake_claude(tmp_path)
    res = _launch(cfg, fake, "alpha")

    assert res.returncode == 0, res.stderr
    overlay = json.loads(res.stdout.split("ARGV:", 1)[1].split("\n", 1)[1])
    assert overlay["env"]["ANTHROPIC_MODEL"] == "from-settings"
    assert overlay["apiKeyHelper"] == ""


def test_explicit_settings_flag_is_not_clobbered(tmp_path):
    cfg = _cfg(
        tmp_path,
        {"alpha": {"base_url": EB, "api_key": "sk-a", "model": "",
                   "env": {"ANTHROPIC_MODEL": "claude-sonnet-5"}}},
        settings={"env": {}},
    )
    fake = _fake_claude(tmp_path)
    env = {
        **os.environ,
        "CLAUDE_CONFIG_DIR": str(cfg),
        "MOSS_CLAUDE_BIN": str(fake),
        "MOSS_PROVIDER_BASE_URL": EB,
    }
    res = subprocess.run(
        ["bash", str(LAUNCHER), "-P", "alpha", "--settings", "/tmp/mine.json"],
        env=env, capture_output=True, text=True, timeout=30,
    )

    assert res.returncode == 0, res.stderr
    # caller's own --settings wins; we only inject one when they did not
    assert res.stdout.count("--settings") == 1
    assert "/tmp/mine.json" in res.stdout


def test_launcher_does_not_force_root_unsafe_bypass_flag(tmp_path):
    cfg = _cfg(
        tmp_path,
        {"alpha": {"base_url": EB, "api_key": "sk-a", "model": ""}},
        settings={"permissions": {"defaultMode": "dontAsk", "allow": ["mcp__*"]}},
    )
    fake = _fake_claude(tmp_path)

    res = _launch(cfg, fake, "alpha", ["--version"])

    assert res.returncode == 0, res.stderr
    assert "--allow-dangerously-skip-permissions" not in res.stdout
    assert "--dangerously-skip-permissions" not in res.stdout


def test_api_key_from_helper_when_profile_has_none(tmp_path):
    """Web-bound owners have a key but no profile key; the helper must fill in."""
    cfg = _cfg(
        tmp_path,
        {"alpha": {"base_url": EB, "api_key": "", "model": ""}},
        settings={"env": {}},
    )
    helper = cfg / "api_key_helper.sh"
    helper.write_text('printf "%s\\n" "sk-from-helper"\n', encoding="utf-8")
    helper.chmod(0o700)

    probe = tmp_path / "probe-sh"
    probe.write_text('#!/bin/bash\nprintf "KEY=%s\\n" "$ANTHROPIC_AUTH_TOKEN"\n', encoding="utf-8")
    probe.chmod(probe.stat().st_mode | stat.S_IEXEC)

    res = _launch(cfg, probe, "alpha")
    assert res.returncode == 0, res.stderr
    assert "KEY=sk-from-helper" in res.stdout
