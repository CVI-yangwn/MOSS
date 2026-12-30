import json
from types import SimpleNamespace

from moss import cli


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.payload).encode()


def test_agent_start_posts_owner_scoped_create_request(monkeypatch, tmp_path, capsys):
    captured = {}

    def fake_urlopen(req, timeout=0):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        captured["headers"] = dict(req.header_items())
        captured["body"] = json.loads(req.data.decode())
        return FakeResponse({"success": True, "name": "codex-cli", "sessionId": "tmux:codex-cli"})

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_urlopen)

    cli.main([
        "agent", "start", "codex",
        "--url", "http://127.0.0.1:8602",
        "--user", "Alice",
        "--dir", str(tmp_path),
        "--name", "codex-cli",
        "--json",
    ])

    assert captured["url"] == "http://127.0.0.1:8602/api/agent/sessions"
    assert captured["method"] == "POST"
    assert captured["headers"]["X-moss-username"] == "Alice"
    assert captured["headers"]["X-moss-user-id"] == "user:alice"
    assert captured["body"]["agentType"] == "codex"
    assert captured["body"]["workDir"] == str(tmp_path)
    assert '"sessionId": "tmux:codex-cli"' in capsys.readouterr().out


def test_agent_config_posts_codex_settings(monkeypatch):
    captured = {}

    def fake_urlopen(req, timeout=0):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode())
        return FakeResponse({"ok": True})

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_urlopen)

    cli.main([
        "agent", "config", "codex",
        "--url", "http://127.0.0.1:8602",
        "--user", "bob",
        "--base-url", "https://codex.example/v1",
        "--api-key", "sk-codex",
        "--model", "codex-test",
        "--provider", "ebill",
    ])

    assert captured["url"] == "http://127.0.0.1:8602/api/settings/agents"
    assert captured["body"] == {
        "codex_base_url": "https://codex.example/v1",
        "codex_api_key": "sk-codex",
        "codex_model": "codex-test",
        "codex_provider": "ebill",
    }
