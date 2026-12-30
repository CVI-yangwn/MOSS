import importlib.util
import json
import os
import subprocess
import tempfile

import pytest


def _load_module(moss_home):
    os.environ["MOSS_HOME"] = moss_home
    # agent_secrets resolves this override at import time. The developer shell
    # normally exports the production owner-home path, so leaving it inherited
    # makes otherwise isolated tmp_path fixtures share real/stale credentials.
    os.environ["MOSS_AGENT_HOMES_DIR"] = os.path.join(moss_home, "agent_homes")
    spec = importlib.util.spec_from_file_location(
        "agent_secrets_under_test",
        os.path.join(os.path.dirname(__file__), "..", "moss", "agent_secrets.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def ag(tmp_path, monkeypatch):
    # A Claude Code shell exports its own model tiers (often with a "[1m]"
    # suffix); launch_env honours them as overrides, so drop them here to
    # exercise the built-in defaults.
    for key in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"):
        monkeypatch.delenv(key, raising=False)
    return _load_module(str(tmp_path))


def test_read_disk_api_key_claude_echo_shape(ag, tmp_path):
    home = tmp_path / "claude"
    home.mkdir()
    (home / "api_key_helper.sh").write_text('#!/usr/bin/env bash\necho "sk-ECHO"\n')
    assert ag._read_disk_api_key(str(home), "claude") == "sk-ECHO"


def test_read_disk_api_key_claude_printf_shape(ag, tmp_path):
    home = tmp_path / "claude"
    home.mkdir()
    (home / "api_key_helper.sh").write_text('#!/usr/bin/env bash\nprintf \'%s\\n\' "sk-PRINTF"\n')
    assert ag._read_disk_api_key(str(home), "claude") == "sk-PRINTF"


def test_read_disk_api_key_codex_auth(ag, tmp_path):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "sk-AUTH"}))
    assert ag._read_disk_api_key(str(home), "codex") == "sk-AUTH"


def test_read_disk_api_key_missing_is_blank(ag, tmp_path):
    assert ag._read_disk_api_key(str(tmp_path / "nope"), "claude") == ""


def test_claude_home_defaults_include_ebill_5_and_5_5_tiers(ag):
    ag.set_owner_config("user:t", "claude", {
        "base_url": "http://ebill.baidu-int.com",
        "api_key": "sk-TEST",
    })

    env = ag.launch_env("user:t", "claude", "/tmp")
    settings = json.load(open(os.path.join(env["CLAUDE_CONFIG_DIR"], "settings.json")))

    assert settings["env"]["ANTHROPIC_MODEL"] == "claude-sonnet-5"
    assert settings["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-5-5"
    assert settings["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-opus-5-5"


def test_claude_home_marks_auto_default_nudge_seen(ag):
    """defaultMode=dontAsk would trigger an unanswerable one-time dialog in tmux."""
    ag.set_owner_config("user:t", "claude", {
        "base_url": "http://ebill.baidu-int.com",
        "api_key": "sk-TEST",
    })
    env = ag.launch_env("user:t", "claude", "/tmp")
    home = env["CLAUDE_CONFIG_DIR"]
    assert json.load(open(os.path.join(home, "settings.json")))["permissions"]["defaultMode"] == "dontAsk"
    state_path = os.path.join(home, ".claude.json")
    assert json.load(open(state_path))["hasSeenAutoDefaultNudge"] is True

    # Existing state keys survive the rewrite.
    state = json.load(open(state_path))
    state["numStartups"] = 7
    json.dump(state, open(state_path, "w"))
    ag.launch_env("user:t", "claude", "/tmp")
    state = json.load(open(state_path))
    assert state["numStartups"] == 7
    assert state["hasSeenAutoDefaultNudge"] is True


def test_vi_edited_claude_key_persists_across_relaunch(ag):
    ag.set_owner_config("user:t", "claude", {
        "base_url": "http://ebill.baidu-int.com/v1",
        "api_key": "sk-INITIAL",
        "model": "claude-sonnet-4-6",
    })
    env = ag.launch_env("user:t", "claude", "/tmp")
    helper = os.path.join(env["CLAUDE_CONFIG_DIR"], "api_key_helper.sh")
    assert subprocess.run(["bash", helper], capture_output=True, text=True).stdout.strip() == "sk-INITIAL"

    # User hand-edits the key file.
    open(helper, "w").write('#!/usr/bin/env bash\nprintf \'%s\\n\' "sk-VIEDITED"\n')
    ag.launch_env("user:t", "claude", "/tmp")

    assert ag.get_owner_config("user:t", "claude")["api_key"] == "sk-VIEDITED"
    assert subprocess.run(["bash", helper], capture_output=True, text=True).stdout.strip() == "sk-VIEDITED"
    assert ag.list_owner_config("user:t")["claude"]["has_api_key"] is True


def test_vi_edited_codex_key_persists(ag):
    ag.set_owner_config("user:t", "codex", {
        "base_url": "http://ebill.baidu-int.com/v1",
        "api_key": "sk-CODEX-INIT",
    })
    env = ag.launch_env("user:t", "codex", "/tmp")
    auth = os.path.join(env["CODEX_HOME"], "auth.json")
    json.dump({"OPENAI_API_KEY": "sk-CODEX-VI"}, open(auth, "w"))
    ag.launch_env("user:t", "codex", "/tmp")
    assert ag.get_owner_config("user:t", "codex")["api_key"] == "sk-CODEX-VI"


def test_unchanged_disk_key_does_not_thrash_secrets(ag):
    ag.set_owner_config("user:t", "claude", {
        "base_url": "http://ebill.baidu-int.com/v1",
        "api_key": "sk-STABLE",
        "model": "claude-sonnet-4-6",
    })
    ag.launch_env("user:t", "claude", "/tmp")
    # Relaunch without touching the file: key stays the same.
    ag.launch_env("user:t", "claude", "/tmp")
    assert ag.get_owner_config("user:t", "claude")["api_key"] == "sk-STABLE"
