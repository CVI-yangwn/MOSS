"""Tmux Chat resolution must use access rights, not personal list preferences."""

import asyncio
import json

import pytest
from starlette.requests import Request

from moss import ownership
from moss.api import agent as agent_api
from moss.api import sessions as tmux_api
from moss.auth import CurrentUser
from moss.services import agent_sessions


@pytest.fixture
def host(monkeypatch, tmp_path):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setenv("MOSS_DEFAULT_USER", "opsadmin")
    monkeypatch.delenv("MOSS_ADMIN_USERS", raising=False)
    sessions = [
        {
            "sessionId": f"{kind}-session", "harness": kind, "alive": True,
            "tmuxSession": f"mixed:{index}", "lastActivity": "2026-12-02T00:00:00Z",
        }
        for index, kind in enumerate(("claude", "codex", "pi", "hermes"))
    ]
    owner = CurrentUser("user:alice", "alice", True)
    for session in sessions:
        ownership.set_session_owner(session["sessionId"], owner)
    monkeypatch.setattr(agent_sessions, "_discover_sessions_cached", lambda harness=None: [dict(s) for s in sessions])
    monkeypatch.setattr(tmux_api, "list_tmux_sessions", lambda force=False: [{"name": "mixed"}])
    monkeypatch.setattr(tmux_api, "_tmux_windows_by_session", lambda: {
        "mixed": [{"index": i, "name": s["harness"], "active": i == 0} for i, s in enumerate(sessions)]
    })
    monkeypatch.setattr(tmux_api, "_pane_claude_sessions", lambda: {("mixed", 0): "claude-session"})

    def detail(sid, harness):
        return next((dict(s) for s in sessions if s["sessionId"] == sid and s["harness"] == harness), None)

    monkeypatch.setattr(tmux_api, "get_agent_session", detail)
    monkeypatch.setattr(agent_api, "get_agent_session", detail)
    return sessions


def request(username=None):
    headers = [] if username is None else [
        (b"x-moss-username", username.encode()),
        (b"x-moss-user-id", f"user:{username}".encode()),
    ]
    return Request({"type": "http", "headers": headers})


def tree(req):
    response = asyncio.run(tmux_api.tmux_tree(req, force_refresh=False))
    assert response.status_code == 200
    return json.loads(response.body)[0]["windows"]


@pytest.mark.parametrize("show_shared", [True, False])
def test_default_admin_opens_every_harness_excluded_from_personal_list(host, show_shared):
    admin = CurrentUser("user:opsadmin", "opsadmin")
    ownership.set_user_preferences(admin, show_shared_sessions=show_shared)
    assert ownership.filter_owned([dict(s) for s in host], admin, "agent") == []

    windows = tree(request())
    assert [w["agent"]["harness"] for w in windows] == ["claude", "codex", "pi", "hermes"]
    for window, session in zip(windows, host):
        assert window["agent"]["sessionId"] == session["sessionId"]
        response = asyncio.run(agent_api.get_session(session["sessionId"], request(), session["harness"]))
        assert response.status_code == 200


@pytest.mark.parametrize("username, readable", [("alice", True), ("bob", False)])
def test_window_identities_and_details_obey_same_owner_permissions(host, username, readable):
    windows = tree(request(username))
    assert [bool(w["agent"]) for w in windows] == [readable] * len(host)
    for session in host:
        response = asyncio.run(agent_api.get_session(session["sessionId"], request(username), session["harness"]))
        assert response.status_code == (200 if readable else 403)


def test_claude_process_fallback_checks_access_without_personal_list(host, monkeypatch):
    monkeypatch.setattr(agent_sessions, "_discover_sessions_cached", lambda harness=None: [])
    assert tree(request())[0]["agent"]["sessionId"] == "claude-session"
    assert tree(request("bob"))[0]["agent"] is None


def test_detached_and_dead_sessions_cannot_claim_window(host):
    host[1]["alive"] = False
    host[2].pop("tmuxSession")
    windows = tree(request())
    assert windows[1]["agent"] is None
    assert windows[2]["agent"] is None
    assert windows[3]["agent"]["harness"] == "hermes"


def test_explicit_read_share_resolves_codex_window(host):
    alice = CurrentUser("user:alice", "alice", True)
    bob = CurrentUser("user:bob", "bob", True)
    ownership.grant_session_share(host[1]["sessionId"], "bob", "read", alice)
    assert ownership.can_read_session(host[1], bob)
    windows = tree(request("bob"))
    assert windows[1]["agent"]["harness"] == "codex"
    assert all(w["agent"] is None for i, w in enumerate(windows) if i != 1)


@pytest.mark.parametrize("active_index", [0, 1, 2, 3])
def test_bare_codex_identity_cannot_claim_active_sibling_window(host, monkeypatch, active_index):
    host.append({
        "sessionId": "stale-codex", "harness": "codex", "alive": True,
        "tmuxSession": "mixed", "cwd": "/shared",
    })
    monkeypatch.setattr(tmux_api, "_tmux_windows_by_session", lambda: {
        "mixed": [{"index": i, "name": s["harness"], "active": i == active_index}
                  for i, s in enumerate(host[:4])]
    })
    windows = tree(request())
    assert [w["agent"]["sessionId"] for w in windows] == [s["sessionId"] for s in host[:4]]


@pytest.mark.parametrize("command", ["bash", "python3.12"])
def test_monitor_shell_does_not_open_stale_bare_codex_chat(host, monkeypatch, command):
    host[:] = [
        {"sessionId": "stale-codex", "harness": "codex", "alive": True, "tmuxSession": "monitor"},
        {"sessionId": "live-codex", "harness": "codex", "alive": True, "tmuxSession": "monitor:1"},
    ]
    monkeypatch.setattr(tmux_api, "list_tmux_sessions", lambda force=False: [{"name": "monitor"}])
    monkeypatch.setattr(tmux_api, "_pane_claude_sessions", lambda: {})
    monkeypatch.setattr(tmux_api, "_tmux_windows_by_session", lambda: {
        "monitor": [
            {"index": 1, "name": "cc", "command": "node", "active": False},
            {"index": 2, "name": "moni", "command": command, "active": True},
        ]
    })
    windows = tree(request())
    assert windows[0]["agent"]["sessionId"] == "live-codex"
    assert windows[1]["agent"] is None


def test_legacy_bare_codex_identity_still_resolves_a_single_window(host, monkeypatch):
    host[:] = [{"sessionId": "codex-session", "harness": "codex", "alive": True, "tmuxSession": "mixed"}]
    monkeypatch.setattr(tmux_api, "_pane_claude_sessions", lambda: {})
    monkeypatch.setattr(tmux_api, "_tmux_windows_by_session", lambda: {
        "mixed": [{"index": 3, "name": "codex", "active": True}]
    })
    assert tree(request())[0]["agent"]["sessionId"] == "codex-session"
