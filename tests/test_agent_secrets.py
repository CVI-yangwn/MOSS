import json
import os
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from moss import agent_secrets


def test_owner_harness_secrets_are_isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))

    for owner in ("alice", "bob"):
        agent_secrets.set_owner_config(f"user:{owner}", "codex", {
            "base_url": f"https://{owner}.example/v1",
            "api_key": f"{owner}-sk",
            "model": f"gpt-{owner}",
        })

    alice_env = agent_secrets.launch_env("user:alice", "codex", str(tmp_path))
    bob_env = agent_secrets.launch_env("user:bob", "codex", str(tmp_path))

    assert alice_env["OPENAI_API_KEY"] == "alice-sk"
    assert bob_env["OPENAI_API_KEY"] == "bob-sk"
    assert alice_env["CODEX_HOME"] != bob_env["CODEX_HOME"]
    alice_config = open(os.path.join(alice_env["CODEX_HOME"], "config.toml")).read()
    assert 'model = "gpt-alice"' in alice_config
    assert "bob" not in alice_config


def test_retired_grok_harness_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    import pytest
    with pytest.raises(ValueError):
        agent_secrets.set_owner_config("user:alice", "grok", {"api_key": "sk"})


def test_codex_owner_home_contains_auth_and_config(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    shared = tmp_path / "shared-codex-skills"
    (shared / "heuristic-learning").mkdir(parents=True)
    (shared / "heuristic-learning" / "SKILL.md").write_text("---\nname: heuristic-learning\n---\n")
    monkeypatch.setattr(agent_secrets, "OWNER_SKILL_SOURCES", (str(shared),))

    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "https://codex.example/v1",
        "api_key": "codex-sk",
        "model": "gpt-test",
        "provider": "test-provider",
    })

    env = agent_secrets.launch_env("user:alice", "codex", str(tmp_path))

    assert env["CODEX_HOME"].endswith("/codex")
    assert env["OPENAI_API_KEY"] == "codex-sk"
    config = open(os.path.join(env["CODEX_HOME"], "config.toml")).read()
    assert 'model = "gpt-test"' in config
    assert 'base_url = "https://codex.example/v1"' in config
    hooks = json.load(open(os.path.join(env["CODEX_HOME"], "hooks.json")))
    hook_names = hooks["hooks"]
    assert "SessionStart" in hook_names
    assert "UserPromptSubmit" in hook_names
    assert "PreToolUse" in hook_names
    prompt_hook = hook_names["UserPromptSubmit"][0]["hooks"][0]
    assert prompt_hook["timeout"] == 5
    assert "moss_prompt_context.sh" in prompt_hook["command"]
    # Authoritative turn-finished signal for notifications (services/completion_notifier.py).
    prompt_commands = [h["command"] for h in hook_names["UserPromptSubmit"][0]["hooks"]]
    assert any(c.endswith("moss_lifecycle_event.sh UserPromptSubmit codex") for c in prompt_commands)
    stop_hook = hook_names["Stop"][0]["hooks"][0]
    assert stop_hook["command"].endswith("moss_lifecycle_event.sh Stop codex")
    session_hook = hook_names["SessionStart"][0]["hooks"][0]
    assert "moss_session_start.sh" in session_hook["command"]
    pretool_commands = [
        h["command"]
        for block in hook_names["PreToolUse"]
        for h in block["hooks"]
    ]
    assert any("block_rm_codex.sh" in command for command in pretool_commands)
    assert any("moss_bash_guard.sh" in command for command in pretool_commands)
    auth = json.load(open(os.path.join(env["CODEX_HOME"], "auth.json")))
    assert auth == {"OPENAI_API_KEY": "codex-sk"}
    owner_skills = os.path.join(env["CODEX_HOME"], "skills")
    assert os.path.isdir(owner_skills)
    assert not os.path.islink(owner_skills)
    assert os.path.islink(os.path.join(owner_skills, "heuristic-learning"))
    assert os.path.isfile(os.path.join(owner_skills, "heuristic-learning", "SKILL.md"))
    assert not os.path.exists(tmp_path / "home" / ".agents" / "skills" / "heuristic-learning")


def test_hermes_owner_env_passes_optional_overrides_without_clobbering_home(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))

    agent_secrets.set_owner_config("user:alice", "hermes", {
        "base_url": "https://hermes.example/v1",
        "api_key": "hermes-sk",
        "model": "gemini-4-neon",
        "provider": "custom",
    })

    env = agent_secrets.launch_env("user:alice", "hermes", str(tmp_path))

    assert "HERMES_HOME" not in env
    assert env["MOSS_HERMES_BASE_URL"] == "https://hermes.example/v1"
    assert env["MOSS_HERMES_API_KEY"] == "hermes-sk"
    assert env["MOSS_HERMES_MODEL"] == "gemini-4-neon"
    assert env["MOSS_HERMES_PROVIDER"] == "custom"

    # Clearing fields returns new sessions to native ~/.hermes config/auth.
    agent_secrets.set_owner_config("user:alice", "hermes", {
        "base_url": "",
        "api_key": "",
        "model": "",
        "provider": "",
    })
    assert agent_secrets.launch_env("user:alice", "hermes", str(tmp_path)) == {}


def test_claude_owner_home_uses_key_helper_not_token_env(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    monkeypatch.setattr(agent_secrets, "GLOBAL_CLAUDE_SETTINGS", str(tmp_path / "home" / ".claude" / "settings.json"))

    agent_secrets.set_owner_config("user:alice", "claude", {
        "base_url": "https://claude.example",
        "api_key": "claude-sk",
        "model": "claude-test",
    })

    env = agent_secrets.launch_env("user:alice", "claude", str(tmp_path))

    assert env["CLAUDE_CONFIG_DIR"].endswith("/claude")
    assert env["ANTHROPIC_CONFIG_DIR"] == env["CLAUDE_CONFIG_DIR"]
    assert env["ANTHROPIC_BASE_URL"] == "https://claude.example"
    assert env["ANTHROPIC_MODEL"] == "claude-test"
    managed = json.load(open(os.path.join(env["CLAUDE_CONFIG_DIR"], "moss-managed-mcp.json")))["mcpServers"]
    assert "moss" in managed
    assert set(managed) <= {"moss", "obscura"}
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    settings = json.load(open(os.path.join(env["CLAUDE_CONFIG_DIR"], "settings.json")))
    assert settings["apiKeyHelper"].endswith("api_key_helper.sh")
    assert "ANTHROPIC_AUTH_TOKEN" not in settings["env"]
    assert settings["permissions"]["defaultMode"] == "dontAsk"
    assert "mcp__moss__*" in settings["permissions"]["allow"]
    assert "mcp__obscura__*" in settings["permissions"]["allow"]
    pretool_commands = [
        hook["command"]
        for group in settings["hooks"]["PreToolUse"]
        for hook in group["hooks"]
    ]
    assert any("block_rm.sh" in command for command in pretool_commands)
    assert any("moss_bash_guard.sh" in command for command in pretool_commands)
    assert os.access(settings["apiKeyHelper"], os.X_OK)


def test_claude_owner_home_exposes_shared_skills(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    agent_secrets.set_owner_config_mode("user:alice", "isolated", chosen=True)
    shared = tmp_path / "shared-claude-skills"
    (shared / "deep-research").mkdir(parents=True)
    (shared / "deep-research" / "SKILL.md").write_text("---\nname: deep-research\n---\n")
    monkeypatch.setattr(agent_secrets, "OWNER_SKILL_SOURCES", (str(shared),))

    env = agent_secrets.launch_env("user:alice", "claude", str(tmp_path))
    owner_skills = os.path.join(env["CLAUDE_CONFIG_DIR"], "skills")

    assert os.path.isdir(owner_skills)
    assert not os.path.islink(owner_skills)
    assert os.path.islink(os.path.join(owner_skills, "deep-research"))
    assert os.path.isfile(os.path.join(owner_skills, "deep-research", "SKILL.md"))


def test_codex_reserved_provider_is_normalized_for_custom_gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "http://ebill.baidu-int.com", "api_key": "key", "model": "m", "provider": "openai",
    })

    env = agent_secrets.launch_env("user:alice", "codex", str(tmp_path))
    config = open(os.path.join(env["CODEX_HOME"], "config.toml")).read()

    assert 'model_provider = "ebill"' in config
    assert env["CODEX_BASE_URL"] == "http://ebill.baidu-int.com/v1"
    assert 'base_url = "http://ebill.baidu-int.com/v1"' in config
    assert "[model_providers.ebill]" in config
    assert "[model_providers.openai]" not in config


def test_claude_owner_base_url_strips_v1_once(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    monkeypatch.setattr(agent_secrets, "GLOBAL_CLAUDE_SETTINGS", str(tmp_path / "home" / ".claude" / "settings.json"))
    agent_secrets.set_owner_config("user:alice", "claude", {
        "base_url": "http://ebill.baidu-int.com/v1/", "api_key": "key", "model": "claude-sonnet-5",
    })

    env = agent_secrets.launch_env("user:alice", "claude", str(tmp_path))
    settings = json.load(open(os.path.join(env["CLAUDE_CONFIG_DIR"], "settings.json")))

    assert env["ANTHROPIC_BASE_URL"] == "http://ebill.baidu-int.com"
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "http://ebill.baidu-int.com"


def test_codex_mcp_servers_survive_launch_env(tmp_path, monkeypatch):
    """launch_env must not wipe a user's [mcp_servers.*] (codex mcp add)."""
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))

    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "https://codex.example/v1",
        "api_key": "codex-sk",
        "model": "gpt-test",
        "provider": "test-provider",
    })

    env = agent_secrets.launch_env("user:alice", "codex", str(tmp_path))
    config_path = os.path.join(env["CODEX_HOME"], "config.toml")
    # simulate a user-run `codex mcp add` between launches
    with open(config_path, "a") as f:
        f.write('\n[mcp_servers.moss_echo]\ncommand = "python3"\nargs = ["/tmp/mcp_echo_server.py"]\n')

    # launch_env again (as a new session start would) and ensure the block lives
    env2 = agent_secrets.launch_env("user:alice", "codex", str(tmp_path))
    config2 = open(os.path.join(env2["CODEX_HOME"], "config.toml")).read()
    assert "[mcp_servers.moss_echo]" in config2
    assert 'command = "python3"' in config2
    assert 'args = ["/tmp/mcp_echo_server.py"]' in config2
    # core template values still there
    assert 'model = "gpt-test"' in config2
    assert 'base_url = "https://codex.example/v1"' in config2


def test_codex_fork_workspace_trust_survives_other_session_launches(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    agent_secrets.set_owner_config("user:alice", "codex", {"api_key": "test-key"})
    first = tmp_path / "fork-source"
    second = tmp_path / "other-project"
    first.mkdir()
    second.mkdir()

    env = agent_secrets.launch_env("user:alice", "codex", str(first))
    agent_secrets.launch_env("user:alice", "codex", str(second))
    projects = tomllib.loads(Path(env["CODEX_HOME"], "config.toml").read_text())["projects"]
    assert projects[str(first)]["trust_level"] == "trusted"
    assert projects[str(second)]["trust_level"] == "trusted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda work: agent_secrets.launch_env("user:alice", "codex", str(work)),
                      (str(first), str(second))))
    projects = tomllib.loads(Path(env["CODEX_HOME"], "config.toml").read_text())["projects"]
    assert projects[str(first)]["trust_level"] == "trusted"
    assert projects[str(second)]["trust_level"] == "trusted"


def test_codex_mcp_recovery_discards_corrupt_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "https://codex.example/v1", "api_key": "key", "model": "m", "provider": "p",
    })
    env = agent_secrets.launch_env("user:alice", "codex", str(tmp_path))
    config_path = os.path.join(env["CODEX_HOME"], "config.toml")
    with open(config_path, "a") as target:
        target.write('\n[mcp_servers.dc]\nurl = "http://localhost/mcp/"\np/"\np/"\n')

    agent_secrets.launch_env("user:alice", "codex", str(tmp_path))
    repaired = open(config_path).read()

    assert '[mcp_servers.dc]' in repaired
    assert 'url = "http://localhost/mcp/"' in repaired
    assert '\np/"' not in repaired
    import tomllib
    tomllib.loads(repaired)


def test_claude_mcp_servers_survive_launch_env(tmp_path, monkeypatch):
    """Claude 2.1 user-scope MCP config belongs in .claude.json."""
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))

    agent_secrets.set_owner_config("user:alice", "claude", {
        "base_url": "https://claude.example/v1",
        "api_key": "claude-sk",
        "model": "claude-test",
    })

    env = agent_secrets.launch_env("user:alice", "claude", str(tmp_path))
    state_path = os.path.join(env["CLAUDE_CONFIG_DIR"], ".claude.json")
    state = json.load(open(state_path))
    assert state["mcpServers"]["moss"]["type"] == "http"
    assert state["mcpServers"]["moss"]["url"] == "http://127.0.0.1:8602/mcp"
    assert state["mcpServers"]["moss"]["headers"]["Authorization"].startswith("Bearer moss-mcp-")
    state["mcpServers"]["moss_echo"] = {
        "type": "stdio", "command": "python3", "args": ["/tmp/mcp_echo_server.py"], "env": {},
    }
    json.dump(state, open(state_path, "w"), indent=2)

    env2 = agent_secrets.launch_env("user:alice", "claude", str(tmp_path))
    state2 = json.load(open(os.path.join(env2["CLAUDE_CONFIG_DIR"], ".claude.json")))
    settings2 = json.load(open(os.path.join(env2["CLAUDE_CONFIG_DIR"], "settings.json")))
    assert state2["mcpServers"]["moss_echo"]["command"] == "python3"
    assert state2["mcpServers"]["moss"]["url"] == "http://127.0.0.1:8602/mcp"
    assert "mcpServers" not in settings2
    assert settings2["env"]["ANTHROPIC_MODEL"] == "claude-test"
    assert "moss_echo" in state2["mcpServers"]


def test_codex_mcp_headers_repr_string_is_repaired(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "https://codex.example/v1", "api_key": "key", "model": "m", "provider": "p",
    })
    env = agent_secrets.launch_env("user:alice", "codex", str(tmp_path))
    config_path = os.path.join(env["CODEX_HOME"], "config.toml")
    with open(config_path, "a") as target:
        target.write('\n[mcp_servers.trace]\nurl = "http://t/mcp"\n'
                     "http_headers = \"{'Authorization': 'Bearer tok'}\"\n"
                     "tool_timeout_sec = 180\n"
                     "ers = \"{'Authorization': 'Bearer tok'}\"\n")

    agent_secrets.launch_env("user:alice", "codex", str(tmp_path))
    import tomllib
    server = tomllib.loads(open(config_path).read())["mcp_servers"]["trace"]
    assert server["http_headers"] == {"Authorization": "Bearer tok"}
    assert server["tool_timeout_sec"] == 180
    assert "ers" not in server

    # and the repaired form survives another render unchanged
    agent_secrets.launch_env("user:alice", "codex", str(tmp_path))
    again = tomllib.loads(open(config_path).read())["mcp_servers"]["trace"]
    assert again == server
