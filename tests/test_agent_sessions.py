from moss import ownership
import asyncio
import json
import threading

from starlette.requests import Request

from moss.agent_bridge.base import AgentCapabilities, AgentHarness, AgentSession, AgentSessionCreate, AgentSessionHistory, HarnessResult
from moss.agent_bridge.registry import AgentBridgeRegistry
from moss.api import agent as agent_api
from moss.auth import CurrentUser
from moss.services import agent_sessions


SID = "shared-session-id"


def _json_request(body: dict) -> Request:
    payload = json.dumps(body).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [(b"x-moss-user-id", b"user:owner"), (b"x-moss-username", b"owner")],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    return Request(scope, receive)


class DummyHarness(AgentHarness):
    def __init__(self, name):
        self._name = name

    @property
    def name(self):
        return self._name

    @property
    def capabilities(self):
        return AgentCapabilities()

    def discover_sessions(self):
        return [AgentSession(session_id=SID, harness=self.name, cwd="/tmp", title=self.name)]

    def get_session(self, session_id):
        if session_id == SID:
            return AgentSession(session_id=SID, harness=self.name, cwd="/tmp", title=self.name)
        return None

    def create_session(self, spec: AgentSessionCreate):
        return HarnessResult(True, {"harness": self.name})

    def send_message(self, session_id: str, message: str):
        return HarnessResult(True, {"harness": self.name})

    def kill_session(self, session_id: str):
        return HarnessResult(True, {"harness": self.name})

    def get_status(self, session_id: str):
        return AgentSession(session_id=session_id, harness=self.name, cwd="/tmp")

    def get_history(self, session_id: str, limit: int = 200, offset: int = 0):
        return None


def test_registry_respects_explicit_harness():
    registry = AgentBridgeRegistry()
    registry.register(DummyHarness("claude"))
    registry.register(DummyHarness("codex"))

    meta = registry.get_session(SID, "codex")
    result = registry.send_message(SID, "hello", "codex")

    assert meta["harness"] == "codex"
    assert result.data["harness"] == "codex"


def test_registry_rejects_unsupported_explicit_harness():
    registry = AgentBridgeRegistry()
    registry.register(DummyHarness("claude"))

    result = registry.send_message(SID, "hello", "missing")

    assert not result.success
    assert result.error == "Session not found"


def test_send_agent_message_keeps_identity_cache_on_success(monkeypatch):
    calls = []

    monkeypatch.setattr(
        agent_sessions.default_registry,
        "send_message",
        lambda *_args: HarnessResult(True, {"harness": "pi"}),
    )
    monkeypatch.setattr(agent_sessions, "clear_agent_session_cache", lambda: calls.append("clear"))

    result = agent_sessions.send_agent_message("tmux:pi-demo", "hello", "pi")

    assert result["success"] is True
    assert calls == []


def test_get_agent_session_uses_cached_identity_without_registry_scan(monkeypatch):
    cached = {"sessionId": SID, "harness": "codex", "jsonlPath": "/tmp/session.jsonl"}
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {"codex": (0.0, [cached])})
    monkeypatch.setattr(agent_sessions, "_SESSION_ID_CACHE", {})
    monkeypatch.setattr(
        agent_sessions.default_registry,
        "get_session",
        lambda *_args: (_ for _ in ()).throw(AssertionError("unexpected cold discovery")),
    )

    assert agent_sessions.get_agent_session(SID, "codex") == cached


def test_dead_session_activity_does_not_look_working(monkeypatch):
    session = {"sessionId": SID, "harness": "codex", "alive": False}
    monkeypatch.setattr(agent_sessions, "_discover_sessions_cached", lambda _harness=None: [dict(session)])
    monkeypatch.setattr(agent_sessions, "filter_owned", lambda sessions, *_args: sessions)
    from moss.core.state import global_activity

    global_activity[f"codex:{SID}"] = "busy"
    try:
        result = agent_sessions.list_agent_sessions(CurrentUser("user:alice", "alice", True), harness="codex")
    finally:
        global_activity.pop(f"codex:{SID}", None)

    assert result[0]["runtimeStatus"] == "offline"


def test_stale_uuid_sharing_live_tmux_is_not_listed(monkeypatch):
    stale = {"sessionId": "old", "harness": "codex", "alive": False, "inTmux": "worker"}
    live = {"sessionId": "new", "harness": "codex", "alive": True, "inTmux": "worker"}
    monkeypatch.setattr(agent_sessions, "_discover_sessions_cached", lambda _harness=None: [stale, live])
    monkeypatch.setattr(agent_sessions, "filter_owned", lambda sessions, *_args: sessions)

    result = agent_sessions.list_agent_sessions(CurrentUser("user:alice", "alice", True), harness="codex")

    assert [item["sessionId"] for item in result] == ["new"]




def test_registry_history_resolves_owning_harness_not_first_match():
    """history() must route to the session's owning harness. A non-owner
    adapter that falls back to pane capture (like grok for a headless pi tmux)
    must not hijack the session just because it sorts first."""
    calls = []

    class HijackingHarness(AgentHarness):
        def __init__(self, name):
            self._name = name
            self.cap = AgentCapabilities()

        @property
        def name(self):
            return self._name

        @property
        def capabilities(self):
            return self.cap

        def discover_sessions(self):
            return []

        def get_session(self, session_id):
            # Does NOT own the session.
            return None

        def create_session(self, spec):
            return HarnessResult(True, {"harness": self.name})

        def send_message(self, session_id, message):
            return HarnessResult(True, {"harness": self.name})

        def kill_session(self, session_id):
            return HarnessResult(True, {"harness": self.name})

        def get_status(self, session_id):
            return None

        def get_history(self, session_id, limit=200, offset=0):
            # Old behavior: claims any tmux it can see with bogus pane text.
            calls.append(("hijack", session_id))
            return AgentSessionHistory(session_id, self.name, "/tmp", [{"role": "assistant", "content": "pane garbage"}])

    class OwnerHarness(HijackingHarness):
        def get_session(self, session_id):
            return AgentSession(session_id=session_id, harness=self.name, cwd="/work", title=self.name)

        def get_history(self, session_id, limit=200, offset=0):
            calls.append(("owner", session_id))
            return AgentSessionHistory(session_id, self.name, "/work", [{"role": "user", "content": "real message"}])

    registry = AgentBridgeRegistry()
    registry.register(HijackingHarness("grok"))
    registry.register(OwnerHarness("pi"))

    result = registry.history(SID)
    assert result["harness"] == "pi"
    assert result["messages"][0]["content"] == "real message"
    assert ("owner", SID) in calls
    assert ("hijack", SID) not in calls


def test_fork_agent_session_preserves_harness_and_context(monkeypatch, tmp_path):
    source_jsonl = tmp_path / "authorized-source.jsonl"
    source_jsonl.write_text(json.dumps({"type": "session_meta", "payload": {"session_id": SID}}) + "\n", encoding="utf-8")
    owner = CurrentUser("user:owner", "owner", True)
    source = {
        "sessionId": SID,
        "harness": "codex",
        "cwd": "/work/demo", "jsonlPath": str(source_jsonl),
        "ownerUserId": owner.user_id,
        "capabilities": {"fork": True},
    }
    calls = []
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: dict(source))
    monkeypatch.setattr(agent_sessions, "create_agent_session", lambda *args, **kwargs: calls.append((args, kwargs)) or {"success": True, "name": "forked"})
    monkeypatch.setattr(agent_sessions, "_wait_for_fork_process", lambda *_args: True)
    monkeypatch.setattr(agent_sessions, "_wait_for_native_fork_identity", lambda *a: {"sessionId": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"})
    monkeypatch.setattr(ownership, "get_session_owner", lambda *a: None)
    monkeypatch.setattr(ownership, "set_session_owner", lambda *a: None)

    result = agent_sessions.fork_agent_session(owner, SID, "codex")

    assert result["success"] is True
    assert result["nativeFork"] is True
    assert result["forkedFrom"] == SID
    assert calls[0][0][2] == "/work/demo"
    assert calls[0][0][5] == "codex"
    assert calls[0][0][7] == SID

    assert calls[0][1] == {
        "fork_source_jsonl_path": str(source_jsonl),
        "fork_source_session_id": SID,
    }


def test_fork_agent_session_cleans_up_failed_startup(monkeypatch, tmp_path):
    source_jsonl = tmp_path / "authorized-source.jsonl"
    source_jsonl.write_text(json.dumps({"type": "session_meta", "payload": {"session_id": SID}}) + "\n", encoding="utf-8")
    owner = CurrentUser("user:owner", "owner", True)
    killed = []
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: {
        "sessionId": SID,
        "harness": "codex",
        "cwd": "/work/demo", "jsonlPath": str(source_jsonl),
        "ownerUserId": owner.user_id,
        "capabilities": {"fork": True},
    })
    monkeypatch.setattr(agent_sessions, "create_agent_session", lambda *_args, **_kwargs: {"success": True, "name": "broken-fork"})
    monkeypatch.setattr(agent_sessions, "_wait_for_fork_process", lambda *_args: False)
    monkeypatch.setattr(agent_sessions, "_fork_startup_error", lambda _name: "No saved session found")
    monkeypatch.setattr("moss.session_manager.kill_tmux_session", lambda name: killed.append(name) or {"success": True})
    monkeypatch.setattr(agent_sessions, "clear_agent_session_cache", lambda: None)

    result = agent_sessions.fork_agent_session(owner, SID, "codex")

    assert result["success"] is False
    assert result["startupFailed"] is True
    assert result["cleanedUp"] is True
    assert "No saved session found" in result["error"]
    assert killed == ["broken-fork"]


def test_fork_request_id_deduplicates_network_retry(monkeypatch):
    calls = []
    agent_api._FORK_DEDUPE.clear()
    monkeypatch.setattr(
        agent_api,
        "fork_agent_session",
        lambda *_args: calls.append(True) or {"success": True, "name": "rio-fork"},
    )

    first = asyncio.run(agent_api.fork_session(
        "tmux:RIO",
        _json_request({"requestId": "same-request"}),
        harness="codex",
    ))
    second = asyncio.run(agent_api.fork_session(
        "tmux:RIO",
        _json_request({"requestId": "same-request"}),
        harness="codex",
    ))
    first_payload = json.loads(first.body)
    second_payload = json.loads(second.body)

    assert calls == [True]
    assert first_payload["requestId"] == "same-request"
    assert second_payload["deduped"] is True
    assert second_payload["name"] == "rio-fork"


def test_fork_api_passes_fast_mode(monkeypatch):
    calls = []
    agent_api._FORK_DEDUPE.clear()

    def fake_fork(*args):
        calls.append(args)
        return {"success": True, "name": "fast-pi", "fastFork": True}

    monkeypatch.setattr(agent_api, "fork_agent_session", fake_fork)

    resp = asyncio.run(agent_api.fork_session(
        "tmux:RIO",
        _json_request({"requestId": "fast-request", "forkHarness": "pi", "forkMode": "fast"}),
        harness="codex",
    ))
    payload = json.loads(resp.body)

    assert payload["success"] is True
    assert payload["fastFork"] is True
    assert calls[0][5] == "pi"
    assert calls[0][6] == "fast"


def test_fork_agent_session_rejects_non_native_harness(monkeypatch):
    owner = CurrentUser("user:owner", "owner", True)
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: {
        "sessionId": SID, "harness": "grok", "cwd": "/tmp",
        "ownerUserId": owner.user_id, "capabilities": {"fork": False},
    })

    result = agent_sessions.fork_agent_session(owner, SID, "grok")

    assert result == {"success": False, "error": "grok does not support native fork"}


def test_shared_reader_can_fork_after_grant(monkeypatch, tmp_path):
    """A user the session was shared to (read-only) must be able to fork it,
    and the resulting fork is owned by the forking user, not the original owner."""
    from moss import ownership

    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})

    source_jsonl = tmp_path / "authorized-source.jsonl"
    source_jsonl.write_text(json.dumps({"type": "session_meta", "payload": {"session_id": SID}}) + "\n", encoding="utf-8")
    alice = CurrentUser("user:alice", "alice", True)   # original owner
    bob = CurrentUser("user:bob", "bob", True)          # shared collaborator
    source = {
        "sessionId": SID, "harness": "claude", "cwd": "/work/demo", "jsonlPath": str(source_jsonl),
        "ownerUserId": alice.user_id, "capabilities": {"fork": True},
    }
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_a, **_k: dict(source))
    calls = []
    monkeypatch.setattr(
        agent_sessions, "create_agent_session",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"success": True, "name": "bob-fork"},
    )
    monkeypatch.setattr(agent_sessions, "_wait_for_fork_process", lambda *_a: True)
    monkeypatch.setattr(agent_sessions, "_wait_for_native_fork_identity", lambda *a: {"sessionId": "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"})
    monkeypatch.setattr(ownership, "get_session_owner", lambda *a: None)
    monkeypatch.setattr(ownership, "set_session_owner", lambda *a: None)
    ownership.set_session_owner(SID, alice)

    # Not shared yet -> Bob is forbidden.
    denied = agent_sessions.fork_agent_session(bob, SID, "claude")
    assert denied == {"success": False, "error": "Forbidden"}
    assert calls == []

    # Grant Bob read-only access, then he can fork with full context inheritance.
    ownership.grant_session_share(agent_sessions.session_share_key(source), "bob", "read", alice)
    granted = agent_sessions.fork_agent_session(bob, SID, "claude")
    assert granted["success"] is True
    assert granted["forkedFrom"] == SID
    assert granted["nativeFork"] is True
    # The fork resumes the original session id but is created as Bob.
    assert calls[0][0][0] is bob
    assert calls[0][0][7] == SID

    assert calls[0][1] == {
        "fork_source_jsonl_path": str(source_jsonl),
        "fork_source_session_id": SID,
    }


def test_kill_fork_parent_is_non_cascading_and_prunes_only_target(monkeypatch):
    owner = CurrentUser("user:owner", "owner", True)
    # A live Claude parent: without a tmux binding, kill only hides the history
    # card (see kill_agent_session) and never reaches the harness.
    parent = {
        "sessionId": "parent-session", "harness": "claude", "ownerUserId": owner.user_id,
        "cwd": "/work/demo", "tmuxSession": "parent-pane", "capabilities": {"kill": True},
    }
    calls = []
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, *_args: dict(parent) if sid == "parent-session" else None)
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda *_args: True)
    monkeypatch.setattr(
        agent_sessions.default_registry,
        "kill_session",
        lambda sid, harness=None: calls.append((sid, harness)) or HarnessResult(True, {"sessionId": sid}),
    )
    monkeypatch.setattr(agent_sessions, "mark_fork_family_member_ended", lambda meta: calls.append(("ended", meta["sessionId"])) or {"updated": 1})
    monkeypatch.setattr(agent_sessions, "remove_session_from_all_groups", lambda meta: calls.append(("prune", meta["sessionId"])))
    monkeypatch.setattr(agent_sessions, "clear_agent_session_cache", lambda: calls.append(("cache",)))

    result = agent_sessions.kill_agent_session("parent-session", owner, "claude")

    assert result["success"] is True
    assert calls == [
        ("parent-session", "claude"),
        ("ended", "parent-session"),
        ("prune", "parent-session"),
        ("cache",),
    ]


def test_kill_fork_child_is_non_cascading_and_does_not_touch_parent(monkeypatch):
    owner = CurrentUser("user:owner", "owner", True)
    child = {
        "sessionId": "child-session", "harness": "codex", "ownerUserId": owner.user_id,
        "cwd": "/work/demo", "forkParentSessionId": "parent-session", "capabilities": {"kill": True},
    }
    calls = []
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, *_args: dict(child) if sid == "child-session" else None)
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda *_args: True)
    monkeypatch.setattr(
        agent_sessions.default_registry,
        "kill_session",
        lambda sid, harness=None: calls.append((sid, harness)) or HarnessResult(True, {"sessionId": sid}),
    )
    monkeypatch.setattr(agent_sessions, "hide_session", lambda sid, _user: calls.append(("hide", sid)))
    monkeypatch.setattr(agent_sessions, "mark_fork_family_member_ended", lambda meta: calls.append(("ended", meta["sessionId"])) or {"updated": 1})
    monkeypatch.setattr(agent_sessions, "remove_session_from_all_groups", lambda meta: calls.append(("prune", meta["sessionId"])))
    monkeypatch.setattr(agent_sessions, "clear_agent_session_cache", lambda: None)

    result = agent_sessions.kill_agent_session("child-session", owner, "codex")

    assert result["success"] is True
    assert calls == [
        ("child-session", "codex"),
        ("hide", "child-session"),
        ("ended", "child-session"),
        ("prune", "child-session"),
    ]
    assert all("parent-session" not in call for call in calls)


def test_list_agent_sessions_caches_raw_discovery_not_owner_filter(monkeypatch):
    calls = []
    refreshed = threading.Event()
    raw_sessions = [
        {"sessionId": "alice-session", "harness": "claude", "cwd": "/a", "ownerUserId": "user:alice"},
        {"sessionId": "bob-session", "harness": "claude", "cwd": "/b", "ownerUserId": "user:bob"},
    ]

    def fake_discover(harness=None):
        calls.append(harness)
        if len(calls) == 6:
            refreshed.set()
        return [dict(item) for item in raw_sessions]

    # Use a local registry: optional host adapters must not determine this fixture.
    registry = AgentBridgeRegistry()
    for name in ("claude", "codex", "dell-pi", "hermes", "grok", "pi"):
        registry.register(DummyHarness(name))
    monkeypatch.setattr(agent_sessions, "default_registry", registry)
    monkeypatch.setattr(registry, "discover_sessions", fake_discover)
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_REFRESHING", set())
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_EVENTS", {})
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_HOOK_STAMPS", {})
    monkeypatch.setattr(agent_sessions, "_fast_tmux_fallback", lambda harness: [])
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE_TTL", 60)

    alice = CurrentUser("user:alice", "alice", True)
    bob = CurrentUser("user:bob", "bob", True)

    assert [s["sessionId"] for s in agent_sessions.list_agent_sessions(alice)] == ["alice-session"]
    assert [s["sessionId"] for s in agent_sessions.list_agent_sessions(bob)] == ["bob-session"]
    assert refreshed.wait(2)
    assert sorted(calls) == ["claude", "codex", "dell-pi", "grok", "hermes", "pi"]


def test_share_agent_session_requires_owner_and_grants_visibility(monkeypatch, tmp_path):
    from moss import ownership

    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(agent_sessions, "can_manage_session", ownership.can_manage_session)
    monkeypatch.setattr(agent_sessions, "grant_session_share", ownership.grant_session_share)
    monkeypatch.setattr(agent_sessions, "list_session_shares", ownership.list_session_shares)
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})

    owner = CurrentUser("user:owner", "owner", True)
    reader = CurrentUser("user:reader", "reader", True)
    session = {"sessionId": SID, "harness": "claude", "cwd": "/tmp", "ownerUserId": owner.user_id}
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: dict(session))
    monkeypatch.setattr(agent_sessions.default_registry, "discover_sessions", lambda harness=None: [dict(session)])
    ownership.set_session_owner(SID, owner)
    ownership.set_user_preferences(reader, show_shared_sessions=False)

    denied = agent_sessions.share_agent_session(SID, reader, "someone", "read")
    granted = agent_sessions.share_agent_session(SID, owner, "reader", "read")

    assert denied == {"success": False, "error": "Forbidden"}
    assert granted["success"]
    assert [s["sessionId"] for s in agent_sessions.list_agent_sessions(reader)] == [SID]
    assert agent_sessions.list_agent_sessions(reader)[0]["accessLevel"] == "read"


def test_update_agent_session_share_changes_role_in_place(monkeypatch, tmp_path):
    from moss import ownership

    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(agent_sessions, "grant_session_share", ownership.grant_session_share)
    monkeypatch.setattr(agent_sessions, "update_session_share", ownership.update_session_share)
    monkeypatch.setattr(agent_sessions, "list_session_shares", ownership.list_session_shares)
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})

    owner = CurrentUser("user:owner", "owner", True)
    session = {"sessionId": SID, "harness": "claude", "cwd": "/tmp", "ownerUserId": owner.user_id}
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: dict(session))
    ownership.set_session_owner(SID, owner)

    # Seed a read-only grant, then promote it to the "user" (write) role.
    agent_sessions.share_agent_session(SID, owner, "reader", "read")
    promoted = agent_sessions.update_agent_session_share(SID, owner, "user:reader", "write")
    assert promoted["success"]
    assert promoted["grant"]["permission"] == "write"
    assert promoted["grant"]["username"] == "reader"
    assert {s["userId"]: s["permission"] for s in promoted["shares"]} == {"user:reader": "write"}

    # Demote back to read to confirm the toggle works both directions.
    demoted = agent_sessions.update_agent_session_share(SID, owner, "user:reader", "read")
    assert demoted["grant"]["permission"] == "read"

    # Updating a user who was never shared must 404 rather than create a grant.
    missing = agent_sessions.update_agent_session_share(SID, owner, "user:ghost", "write")
    assert missing == {"success": False, "error": "Share not found"}

    # Invalid roles are rejected.
    bad = agent_sessions.update_agent_session_share(SID, owner, "user:reader", "admin")
    assert not bad["success"]
    assert "permission" in bad["error"]


def test_update_agent_session_share_requires_access(monkeypatch, tmp_path):
    from moss import ownership

    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(agent_sessions, "update_session_share", ownership.update_session_share)
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})

    owner = CurrentUser("user:owner", "owner", True)
    stranger = CurrentUser("user:stranger", "stranger", True)
    session = {"sessionId": SID, "harness": "claude", "cwd": "/tmp", "ownerUserId": owner.user_id}
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: dict(session))
    ownership.set_session_owner(SID, owner)
    agent_sessions.share_agent_session(SID, owner, "reader", "read")

    denied = agent_sessions.update_agent_session_share(SID, stranger, "user:reader", "write")
    assert denied == {"success": False, "error": "Forbidden"}


def test_update_share_api_maps_status_codes(monkeypatch):
    def fake_update(session_id, user, target_user_id, permission, harness):
        assert target_user_id == "user:reader"
        assert permission == "write"
        return {"success": True, "grant": {"permission": permission}}

    monkeypatch.setattr(agent_api, "update_agent_session_share", fake_update)
    ok = asyncio.run(agent_api.update_share(SID, "user:reader", _json_request({"permission": "write"}), harness=""))
    assert ok.status_code == 200

    monkeypatch.setattr(
        agent_api, "update_agent_session_share",
        lambda *a, **k: {"success": False, "error": "Share not found"},
    )
    not_found = asyncio.run(agent_api.update_share(SID, "user:ghost", _json_request({"permission": "write"}), harness=""))
    assert not_found.status_code == 404

    monkeypatch.setattr(
        agent_api, "update_agent_session_share",
        lambda *a, **k: {"success": False, "error": "Forbidden"},
    )
    forbidden = asyncio.run(agent_api.update_share(SID, "user:reader", _json_request({"permission": "write"}), harness=""))
    assert forbidden.status_code == 403


def test_frozen_share_link_caps_history_at_creation(monkeypatch, tmp_path):
    from moss import ownership

    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})

    owner = CurrentUser("user:owner", "owner", True)
    session = {"sessionId": SID, "harness": "claude", "cwd": "/tmp", "ownerUserId": owner.user_id}
    messages = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "two"},
        {"role": "user", "content": "three"},
    ]

    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: dict(session))
    monkeypatch.setattr(agent_sessions, "get_agent_history", lambda *_args: {
        "success": True,
        "messages": list(messages),
    })
    ownership.set_session_owner(SID, owner)

    link = agent_sessions.create_agent_session_share_link(SID, owner, "claude", frozen=True)
    assert link["success"]
    messages.append({"role": "assistant", "content": "new secret"})

    frozen = agent_sessions.get_agent_history_by_share_link(link["link"]["token"], limit=10, offset=0)
    assert frozen["success"]
    assert frozen["frozen"] is True
    assert [m["content"] for m in frozen["messages"]] == ["one", "two", "three"]


def test_frozen_share_link_uses_timestamp_boundary_when_count_is_inconsistent(monkeypatch, tmp_path):
    from moss import ownership

    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})

    owner = CurrentUser("user:owner", "owner", True)
    session = {"sessionId": SID, "harness": "codex", "cwd": "/tmp", "ownerUserId": owner.user_id}
    messages = [
        {"role": "user", "content": "before", "timestamp": "2026-07-24T08:00:00Z"},
        {"role": "assistant", "content": "also before", "timestamp": "2026-07-24T08:00:01Z"},
        {"role": "assistant", "content": "after", "timestamp": "2026-07-24T08:05:00Z"},
    ]

    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: dict(session))
    monkeypatch.setattr(agent_sessions, "get_agent_history", lambda *_args: {
        "success": True,
        "messages": list(messages),
    })
    ownership.set_session_owner(SID, owner)

    link = ownership.create_session_share_link(
        agent_sessions.session_share_key(session),
        SID,
        "codex",
        owner,
        frozen=True,
        frozen_message_count=15399,
        frozen_at=1784880001,
    )

    frozen = agent_sessions.get_agent_history_by_share_link(link["token"], limit=10, offset=0)

    assert frozen["success"]
    assert frozen["frozen"] is True
    assert [m["content"] for m in frozen["messages"]] == ["before", "also before"]


def test_compact_export_filters_tool_noise(monkeypatch):
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: {
        "sessionId": SID,
        "harness": "codex",
        "cwd": "/tmp/project",
        "cwdShort": "project",
    })
    monkeypatch.setattr(agent_sessions, "get_agent_history", lambda *_args: {
        "success": True,
        "harness": "codex",
        "messages": [
            {"role": "user", "content": "please migrate this session"},
            {"role": "tool_result", "content": "large raw tool output"},
            {"role": "assistant", "parts": [{"type": "text", "text": "migration notes"}]},
        ],
    })

    result = agent_sessions.export_agent_history(SID, "codex", "markdown", compact=True)

    assert result["success"]
    assert result["filename"] == "moss-shared-session-id.compact.md"
    assert "Harness: `codex`" in result["content"]
    assert "please migrate this session" in result["content"]
    assert "migration notes" in result["content"]
    assert "large raw tool output" not in result["content"]


def test_export_turn_range_uses_user_turn_boundaries(monkeypatch):
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *_args: {
        "sessionId": SID,
        "harness": "claude",
        "cwd": "/tmp/project",
        "cwdShort": "project",
    })
    monkeypatch.setattr(agent_sessions, "get_agent_history", lambda *_args: {
        "success": True,
        "harness": "claude",
        "messages": [
            {"role": "user", "content": "turn one"},
            {"role": "assistant", "content": "answer one"},
            {"role": "user", "content": "turn two"},
            {"role": "tool_result", "content": "tool output for two"},
            {"role": "assistant", "content": "answer two"},
            {"role": "user", "content": "turn three"},
            {"role": "assistant", "content": "answer three"},
        ],
    })

    result = agent_sessions.export_agent_history(SID, "claude", "markdown", False, 2, 2)

    assert result["success"]
    assert result["filename"] == "moss-shared-session-id.turns-2-2.md"
    assert result["turnRange"] == {"start": 2, "end": 2}
    assert "turn two" in result["content"]
    assert "tool output for two" in result["content"]
    assert "answer two" in result["content"]
    assert "turn one" not in result["content"]
    assert "turn three" not in result["content"]


def test_persisted_history_identity_avoids_cold_discovery(tmp_path, monkeypatch):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("{}\n", encoding="utf-8")
    identity_file = tmp_path / "identities.json"
    identity_file.write_text(json.dumps({
        "codex:session-cold": {
            "sessionId": "session-cold",
            "harness": "codex",
            "cwd": "/work/project",
            "jsonlPath": str(rollout),
        }
    }), encoding="utf-8")
    monkeypatch.setattr(agent_sessions, "_HISTORY_IDENTITY_PATH", str(identity_file))
    agent_sessions._SESSION_ID_CACHE.clear()
    agent_sessions._DISCOVERY_CACHE.clear()

    result = agent_sessions.get_cached_agent_session("session-cold", "codex")

    assert result["jsonlPath"] == str(rollout)


def test_persisted_claude_identity_avoids_restart_warming(tmp_path, monkeypatch):
    rollout = tmp_path / "claude.jsonl"
    rollout.write_text("{}\n", encoding="utf-8")
    identity_file = tmp_path / "identities.json"
    monkeypatch.setattr(agent_sessions, "_HISTORY_IDENTITY_PATH", str(identity_file))
    monkeypatch.setattr("moss.session_manager.get_jsonl_path", lambda *_args: str(rollout))
    agent_sessions._SESSION_ID_CACHE.clear()
    agent_sessions._DISCOVERY_CACHE.clear()

    agent_sessions._persist_history_identities([{
        "sessionId": "claude-cold",
        "harness": "claude",
        "cwd": "/work/project",
        "alive": True,
    }])
    result = agent_sessions.get_cached_agent_session("claude-cold", "claude")

    assert result["harness"] == "claude"
    assert result["jsonlPath"] == str(rollout)
    assert result["alive"] is True


def test_cleared_predecessor_not_served_as_live_after_new(tmp_path, monkeypatch):
    # /new (and /clear) rotate a pane to a fresh UUID. Once discovery has run and
    # no longer returns the old id, its persisted predecessor identity must be
    # served as read-only history — never a live, pane-bound card (the /new bug:
    # the frozen predecessor kept showing alive + bound to the pane).
    rollout = tmp_path / "old.jsonl"
    rollout.write_text("{}\n", encoding="utf-8")
    identity_file = tmp_path / "identities.json"
    monkeypatch.setattr(agent_sessions, "_HISTORY_IDENTITY_PATH", str(identity_file))
    monkeypatch.setattr("moss.session_manager.get_jsonl_path", lambda *_a: str(rollout))
    agent_sessions._SESSION_ID_CACHE.clear()
    agent_sessions._DISCOVERY_CACHE.clear()
    # Persist the predecessor as it looked while live (alive + bound to a pane).
    agent_sessions._persist_history_identities([{
        "sessionId": "old-uuid", "harness": "claude", "cwd": "/w",
        "alive": True, "tmuxSession": "sess:0.0",
    }])
    # Discovery has since run and returns only the /new successor, not old-uuid.
    agent_sessions._DISCOVERY_CACHE["claude"] = (0.0, [
        {"sessionId": "new-uuid", "harness": "claude", "alive": True, "tmuxSession": "sess:0.0"},
    ])
    old = agent_sessions.get_cached_agent_session("old-uuid", "claude")
    assert old is not None and old["alive"] is False
    assert "tmuxSession" not in old and "inTmux" not in old
    # The live successor is still served as running from the discovery snapshot.
    assert agent_sessions.get_cached_agent_session("new-uuid", "claude")["alive"] is True
    agent_sessions._SESSION_ID_CACHE.clear()
    agent_sessions._DISCOVERY_CACHE.clear()


def test_hydrate_persisted_identities_seeds_hot_cache(tmp_path, monkeypatch):
    claude = tmp_path / "claude.jsonl"
    codex = tmp_path / "codex.jsonl"
    claude.write_text("{}\n")
    codex.write_text("{}\n")
    identity_file = tmp_path / "identities.json"
    identity_file.write_text(json.dumps({
        "claude:cold-claude": {"sessionId": "cold-claude", "harness": "claude", "jsonlPath": str(claude)},
        "codex:cold-codex": {"sessionId": "cold-codex", "harness": "codex", "jsonlPath": str(codex)},
        "pi:missing": {"sessionId": "missing", "harness": "pi", "jsonlPath": str(tmp_path / "gone")},
    }))
    monkeypatch.setattr(agent_sessions, "_HISTORY_IDENTITY_PATH", str(identity_file))
    agent_sessions._SESSION_ID_CACHE.clear()

    assert agent_sessions.hydrate_persisted_history_identities() == 2
    assert agent_sessions.get_cached_agent_session("cold-claude", "claude")["jsonlPath"] == str(claude)
    assert agent_sessions.get_cached_agent_session("cold-codex", "codex")["jsonlPath"] == str(codex)
    assert agent_sessions.get_cached_agent_session("missing", "pi") is None


def test_codex_cold_cache_does_not_create_bare_tmux_identity(monkeypatch):
    monkeypatch.setattr("moss.session_manager.list_tmux_sessions", lambda: [
        {"name": "shared", "agentType": "codex", "cwd": "/shared"},
    ])
    assert agent_sessions._fast_tmux_fallback("codex") == []


def test_codex_placeholder_history_does_not_use_stale_cached_rollout(tmp_path, monkeypatch):
    from moss.agent_bridge.builtin import CodexHarness

    old = tmp_path / "old.jsonl"
    old.write_text('{"type":"session_meta"}\n')
    monkeypatch.setattr(CodexHarness, "_linked_jsonl_session_for_tmux",
                        lambda name, *, exact=False: None)
    result = agent_sessions.get_agent_history_from_meta({
        "sessionId": "tmux:shared:7", "harness": "codex", "alive": True,
        "inTmux": "shared:7", "jsonlPath": str(old),
    })
    assert result["messages"] == []


def test_wait_for_fork_process_returns_true_when_process_stable(monkeypatch):
    import time
    state = {"calls": 0}

    def fake_live(_name, _harness):
        state["calls"] += 1
        return True

    monkeypatch.setattr("moss.session_manager.tmux_has_live_agent_process", fake_live)
    start = time.monotonic()
    ok = agent_sessions._wait_for_fork_process("forked", "pi", timeout_seconds=10)
    assert ok is True
    assert time.monotonic() - start < 5


def test_wait_for_fork_process_fails_fast_when_process_dies(monkeypatch):
    import time
    calls = {"n": 0}

    def fake_live(_name, _harness):
        calls["n"] += 1
        return calls["n"] <= 1  # appears once, then dies

    monkeypatch.setattr("moss.session_manager.tmux_has_live_agent_process", fake_live)
    start = time.monotonic()
    ok = agent_sessions._wait_for_fork_process("broken", "pi", timeout_seconds=30)
    elapsed = time.monotonic() - start
    assert ok is False
    assert elapsed < 10, f"should fail fast, took {elapsed:.1f}s"


def test_wait_for_fork_process_fails_fast_on_pane_error(monkeypatch):
    import time
    monkeypatch.setattr("moss.session_manager.tmux_has_live_agent_process", lambda *_args: False)
    monkeypatch.setattr(
        agent_sessions,
        "_fork_startup_error",
        lambda _name: "Error: Cannot fork: source session file is empty or invalid: /tmp/x.jsonl",
    )
    start = time.monotonic()
    ok = agent_sessions._wait_for_fork_process("errored", "pi", timeout_seconds=30)
    elapsed = time.monotonic() - start
    assert ok is False
    assert elapsed < 10, f"should fail fast, took {elapsed:.1f}s"


def test_wait_for_fork_process_ignores_benign_pane_text(monkeypatch):
    import time
    monkeypatch.setattr("moss.session_manager.tmux_has_live_agent_process", lambda *_args: False)
    # No fatal pattern: the wait should keep polling until the deadline.
    monkeypatch.setattr(agent_sessions, "_fork_startup_error", lambda _name: "Setting up workspace...")
    start = time.monotonic()
    ok = agent_sessions._wait_for_fork_process("slow", "pi", timeout_seconds=2)
    elapsed = time.monotonic() - start
    assert ok is False
    assert elapsed >= 1.5, f"should keep waiting, took {elapsed:.1f}s"


def test_list_agent_sessions_keeps_dead_sessions_when_non_tmux_live_session_exists(monkeypatch):
    from moss.services.agents import discovery

    alice = CurrentUser("user:alice", "alice", True)
    raw = [
        # Alive headless/non-tmux session (no tmuxSession / inTmux)
        {"sessionId": "live-headless", "harness": "claude", "alive": True, "tmuxSession": None, "ownerUserId": alice.user_id},
        # Alive tmux window in society:0
        {"sessionId": "live-win0", "harness": "claude", "alive": True, "tmuxSession": "society:0.0", "ownerUserId": alice.user_id},
        # Dead history session with no tmuxSession (must NOT be hidden by live-headless!)
        {"sessionId": "dead-codex", "harness": "codex", "alive": False, "tmuxSession": None, "ownerUserId": alice.user_id},
        # Dead session from a DIFFERENT window society:2 (must NOT be hidden by society:0!)
        {"sessionId": "dead-win2", "harness": "agy", "alive": False, "tmuxSession": "society:2.0", "ownerUserId": alice.user_id},
        # Stale dead session claiming the EXACT same live window society:0 (SHOULD be hidden)
        {"sessionId": "stale-win0", "harness": "codex", "alive": False, "tmuxSession": "society:0", "ownerUserId": alice.user_id},
    ]
    monkeypatch.setattr(discovery, "_discover_sessions_cached", lambda harness=None: [dict(s) for s in raw])
    monkeypatch.setattr(discovery, "filter_owned", lambda sessions, user, kind: sessions)

    result = discovery.list_agent_sessions(alice, include_dead=True)
    ids = {s["sessionId"] for s in result}
    assert "live-headless" in ids
    assert "live-win0" in ids
    assert "dead-codex" in ids
    assert "dead-win2" in ids
    assert "stale-win0" not in ids
