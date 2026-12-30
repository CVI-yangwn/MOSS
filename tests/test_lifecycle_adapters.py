"""Hermes lifecycle adapter tests."""

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from moss.services import completion_notifier as notifier
from moss.services import hermes_hooks, lifecycle_events

ROOT = Path(__file__).resolve().parents[1]
WANTED = hermes_hooks.wanted_commands()

# Shaped like a real Hermes config: comments, long lists, a hand-written hook.
USER_CONFIG = """\
# my hermes config
model: gpt-6
approvals:
  deny:
    - sudo   # never
hooks:
  pre_tool_call:
    - matcher: terminal
      command: /home/me/.hermes/agent-hooks/command_guard.py
      timeout: 10
      fail_closed: true
mcp_servers:
  memory:
    url: http://example/mcp
"""


def _hooks(text):
    return yaml.safe_load(text)["hooks"]


def test_hermes_patch_is_pure_insertion_and_keeps_the_users_own_hook():
    import difflib

    patched = hermes_hooks.patch_config_text(USER_CONFIG, WANTED)
    ops = difflib.SequenceMatcher(None, USER_CONFIG.splitlines(), patched.splitlines()).get_opcodes()
    # Not one original line is changed or removed: comments, layout and order all survive.
    assert {tag for tag, *_ in ops} <= {"equal", "insert"}
    assert "# my hermes config" in patched and "- sudo   # never" in patched
    hooks = _hooks(patched)
    assert hooks["pre_tool_call"][0]["fail_closed"] is True
    for event, command in WANTED.items():
        assert hooks[event] == [{"command": command, "timeout": hermes_hooks.HOOK_TIMEOUT_SECONDS}]
    rest = yaml.safe_load(patched)
    rest["hooks"].pop("pre_llm_call")
    rest["hooks"].pop("post_llm_call")
    assert rest == yaml.safe_load(USER_CONFIG)


def test_hermes_patch_is_idempotent():
    once = hermes_hooks.patch_config_text(USER_CONFIG, WANTED)
    assert hermes_hooks.patch_config_text(once, WANTED) is None


@pytest.mark.parametrize("text", [
    "model: x\n",                              # no hooks key at all
    "model: x\nhooks: {}\nmcp: 1\n",           # empty inline mapping
    "model: x\nhooks:\nmcp: 1\n",              # null
    "model: x",                                # no trailing newline
    "",                                        # empty file
])
def test_hermes_patch_handles_missing_or_empty_hooks_blocks(text):
    patched = hermes_hooks.patch_config_text(text, WANTED)
    assert set(_hooks(patched)) == set(WANTED)
    before = yaml.safe_load(text) or {}
    after = yaml.safe_load(patched)
    after.pop("hooks")
    before.pop("hooks", None)
    assert after == before  # nothing but the hooks block changed


def test_hermes_patch_extends_an_existing_event_list_without_dropping_the_users_entry():
    text = USER_CONFIG.replace("hooks:\n", "hooks:\n  post_llm_call:\n    - command: /home/me/mine.sh\n      timeout: 5\n", 1)
    patched = hermes_hooks.patch_config_text(text, WANTED)
    commands = [item["command"] for item in _hooks(patched)["post_llm_call"]]
    assert "/home/me/mine.sh" in commands and WANTED["post_llm_call"] in commands


@pytest.mark.parametrize("text", [
    "hooks: [1, 2]\n",                       # not a mapping
    "hooks: {pre_tool_call: []}\n",          # non-empty inline value: refuse to guess
    "- just\n- a list\n",                    # not a mapping at all
    "hooks:\n  pre_llm_call: {a: 1}\n",      # event is not a plain block list
])
def test_hermes_patch_refuses_shapes_it_cannot_edit_safely(text):
    with pytest.raises(hermes_hooks.UnsafeConfig):
        hermes_hooks.patch_config_text(text, WANTED)


def test_hermes_install_backs_up_edits_records_consent_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_HERMES_HOOKS", "1")
    home = tmp_path / ".hermes"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text(USER_CONFIG)
    os.chmod(config, 0o600)
    (home / "shell-hooks-allowlist.json").write_text(json.dumps({"approvals": [
        {"event": "pre_tool_call", "command": "/home/me/.hermes/agent-hooks/command_guard.py"}]}))

    first = hermes_hooks.install_hermes_lifecycle_hooks(home)
    assert first["ok"] and first["changed"] and first["consent"]
    assert Path(first["backup"]).read_text() == USER_CONFIG          # the original is kept
    assert (config.stat().st_mode & 0o777) == 0o600                  # secrets stay private
    approvals = json.loads((home / "shell-hooks-allowlist.json").read_text())["approvals"]
    assert {(a["event"], a["command"]) for a in approvals} >= {(e, c) for e, c in WANTED.items()}
    assert any(a["event"] == "pre_tool_call" for a in approvals)     # the user's own approval survives

    second = hermes_hooks.install_hermes_lifecycle_hooks(home)
    assert second["ok"] and second["changed"] is False
    assert len(list(home.glob("config.yaml.moss-bak-*"))) == 1


def test_hermes_install_never_creates_a_config_nor_touches_an_unsafe_one(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_HERMES_HOOKS", "1")
    empty_home = tmp_path / "none"
    empty_home.mkdir()
    assert hermes_hooks.install_hermes_lifecycle_hooks(empty_home)["reason"] == "no config.yaml"
    assert not (empty_home / "config.yaml").exists()

    odd = tmp_path / "odd"
    odd.mkdir()
    (odd / "config.yaml").write_text("hooks: [1]\n")
    result = hermes_hooks.install_hermes_lifecycle_hooks(odd)
    assert result["ok"] is False and (odd / "config.yaml").read_text() == "hooks: [1]\n"


def test_hermes_install_can_be_switched_off(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_HERMES_HOOKS", "0")
    (tmp_path / "config.yaml").write_text(USER_CONFIG)
    assert hermes_hooks.install_hermes_lifecycle_hooks(tmp_path)["reason"] == "disabled"
    assert (tmp_path / "config.yaml").read_text() == USER_CONFIG


# ----------------------------------------------------------------------------------- hermes events

@pytest.fixture
def bus(monkeypatch):
    published = []

    async def fake_publish(event, *, record=True):
        published.append(event)
        return {**event, "id": f"e{len(published)}", "timestamp": time.time()}

    monkeypatch.setattr(notifier.event_bus, "publish", fake_publish)
    monkeypatch.setattr(lifecycle_events, "tmux_pane_identity", lambda pane: {
        "tmuxSession": "monitor:8.0", "tmuxWindowName": "mob_need", "tmuxPaneId": pane, "tmuxSessionName": "monitor"})
    return published


def _hermes_post_llm_call(**extra):
    payload = {"hook_event_name": "post_llm_call", "harness": "hermes", "tmux_pane": "%255",
               "session_id": "local-abc", "cwd": "/work/x", "tool_name": None, "profile": "default",
               "extra": {"turn_id": "t1", "assistant_response": "done: tests green", "model": "m"}}
    payload.update(extra)
    return payload


def test_hermes_post_llm_call_reads_turn_id_and_reply_from_the_extra_block(bus, monkeypatch):
    monkeypatch.setattr(lifecycle_events, "_is_hermes_subagent", lambda sid: False)
    result = asyncio.run(lifecycle_events.handle_lifecycle_hook(_hermes_post_llm_call()))
    assert result["published"] is True
    assert bus[0]["summary"] == "done: tests green" and bus[0]["tmuxWindowName"] == "mob_need"
    again = asyncio.run(lifecycle_events.handle_lifecycle_hook(_hermes_post_llm_call()))
    assert again["published"] is False  # same turn_id


def test_hermes_pre_llm_call_does_not_silence_polling_until_post_llm_call(bus):
    asyncio.run(lifecycle_events.handle_lifecycle_hook(_hermes_post_llm_call(hook_event_name="pre_llm_call")))
    assert bus == [] and not notifier.hook_capable("hermes", "local-abc")


def test_hermes_subagent_sessions_are_not_windows_and_stay_silent(bus, monkeypatch):
    monkeypatch.setattr(lifecycle_events, "_is_hermes_subagent", lambda sid: True)
    result = asyncio.run(lifecycle_events.handle_lifecycle_hook(_hermes_post_llm_call()))
    assert result["handled"] is False and bus == []


def test_is_hermes_subagent_reads_the_session_source(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT)")
    con.executemany("INSERT INTO sessions VALUES (?, ?)", [("sub", "subagent"), ("main", "cli")])
    con.commit()
    con.close()
    monkeypatch.setenv("MOSS_HERMES_HOME", str(tmp_path))
    assert lifecycle_events._is_hermes_subagent("sub") is True
    assert lifecycle_events._is_hermes_subagent("main") is False
    assert lifecycle_events._is_hermes_subagent("unknown") is False


# ----------------------------------------------------------------------------------- errors

def test_an_errored_stop_is_announced_as_an_error_not_as_done(bus):
    payload = {"hook_event_name": "Stop", "harness": "claude", "tmux_pane": "%9", "session_id": "claude-1",
               "terminationReason": "ERROR", "error": "Connection error.: bad port", "last_assistant_message": ""}
    asyncio.run(lifecycle_events.handle_lifecycle_hook(payload))
    assert bus[0]["outcome"] == "error" and bus[0]["error"] == "Connection error.: bad port"


def test_alert_text_says_failed_when_the_run_failed():
    from moss.api import alerts
    title, body = asyncio.run(alerts.alert_text({
        "type": "session.completed", "cwdShort": "proj", "tmuxWindowName": "w", "outcome": "error",
        "error": "rate limited", "sessionId": "s", "harness": "claude"}))
    assert title == "proj · w 任务出错" and body == "rate limited"


# ----------------------------------------------------------------------------------- script

def test_hook_script_survives_a_huge_payload_and_does_not_forward_the_conversation(tmp_path):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        # Hermes ships the whole conversation; >128 KiB would break an env-var based hand-off.
        payload = {"hook_event_name": "post_llm_call", "session_id": "s",
                   "extra": {"turn_id": "t", "assistant_response": "ok",
                             "conversation_history": [{"role": "user", "content": "x" * 5000}] * 200}}
        assert len(json.dumps(payload)) > 900_000
        env = {**os.environ, "MOSS_HOOK_SYNC": "1", "TMUX_PANE": "%9", "MOSS_URL": f"http://10.0.0.9:{server.server_port}"}
        result = subprocess.run(["bash", str(ROOT / "scripts" / "hooks" / "moss_lifecycle_event.sh"), "post_llm_call", "hermes"],
                                input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=30)
    finally:
        server.shutdown()
    assert result.returncode == 0 and result.stdout == "" and result.stderr == ""
    body = received["body"]
    assert body["harness"] == "hermes" and body["extra"]["turn_id"] == "t"
    assert "conversation_history" not in body["extra"]
