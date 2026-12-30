from types import SimpleNamespace
import json
import os
import time
from datetime import datetime, timezone

from starlette.requests import Request

from moss.agent_bridge import (
    AgentBridgeRegistry,
    AgentCapabilities,
    AgentSession,
    AgentSessionCreate,
    HarnessResult,
)
from moss.agent_bridge.builtin import (
    ClaudeHarness,
    CodexHarness,
    _codex_tmux_idle,
    _latest_model_from_jsonl,
    _parse_grok_pane_history,
)
from moss.auth import CurrentUser, fleet_signature_headers, fleet_user
from moss.event_bus import EventBus
from moss.fleet import FleetConfig, FleetRuntime, NodeRegistry, validate_base_url
from moss.api import fleet as fleet_api
from moss.api import worker as worker_api
from moss.api import cluster as cluster_api
from moss.services import cluster as cluster_svc


class FakeHarness:
    name = "fake"
    capabilities = AgentCapabilities(acp=True)

    def discover_sessions(self):
        return [
            AgentSession(
                harness=self.name,
                session_id="s1",
                cwd="/work/demo",
                alive=True,
                status="idle",
                capabilities=self.capabilities,
            )
        ]

    def get_session(self, session_id):
        return self.discover_sessions()[0] if session_id == "s1" else None

    def create_session(self, spec: AgentSessionCreate):
        return HarnessResult(True, {"cwd": spec.cwd, "harness": self.name})

    def get_history(self, session_id, limit=200, offset=0):
        return None

    def send_message(self, session_id, message):
        return HarnessResult(True, {"echo": message})

    def interrupt(self, session_id):
        return HarnessResult(True)

    def kill_session(self, session_id):
        return HarnessResult(True)

    def get_status(self, session_id):
        return None


def _config(mode: str = "standalone") -> FleetConfig:
    return FleetConfig(
        mode=mode,
        node_id="node-a",
        node_name="Node A",
        advertise_url="http://127.0.0.1:8601",
        ray_address="auto",
        namespace="moss",
        registry_name="moss-fleet-registry",
        heartbeat_seconds=10,
        ttl_seconds=30,
        request_timeout_seconds=3,
        cluster_secret="",
        disable_background_tasks=False,
    )


def test_agent_bridge_registry_exposes_harness_sessions():
    registry = AgentBridgeRegistry()
    registry.register(FakeHarness())

    sessions = registry.discover_sessions()

    assert registry.names() == ["fake"]
    assert sessions[0]["harness"] == "fake"
    assert sessions[0]["globalSessionId"] == "local:fake:s1"
    assert registry.send_message("s1", "hello").public()["echo"] == "hello"


def test_default_registry_includes_hermes_and_excludes_dsh():
    from moss.agent_bridge.registry import default_registry

    assert "hermes" in default_registry.names()
    assert "dsh" not in default_registry.names()


def test_codex_status_exposes_rate_limit_recovery(monkeypatch):
    from moss.agent_bridge import builtin

    sid = "12345678-1234-1234-1234-123456789abc"
    session = AgentSession(
        harness="codex",
        session_id=sid,
        cwd="/work/demo",
        alive=True,
        tmux_session="codex-demo",
        capabilities=CodexHarness.capabilities,
    )
    monkeypatch.setattr(CodexHarness, "get_session", lambda *_args: session)
    monkeypatch.setattr(CodexHarness, "_input_target", lambda *_args: "%220")
    monkeypatch.setattr(builtin, "find_codex_tmux_for_session", lambda _sid: "codex-demo")
    monkeypatch.setattr(builtin, "check_tmux_waiting", lambda *_args: {"waiting": False})
    monkeypatch.setattr(builtin, "_codex_tmux_idle", lambda _name: True)
    monkeypatch.setattr(
        builtin.codex_429_recovery,
        "status_for",
        lambda _name: {"enabled": True, "status": "detected", "attempts": 0},
    )

    status = CodexHarness().get_status(sid).public()

    assert status["status"] == "rate_limited"
    assert status["recovery"]["status"] == "detected"


def test_claude_kill_stops_exact_authoritative_tmux_session(monkeypatch):
    harness = ClaudeHarness()
    stopped = []
    monkeypatch.setattr(harness, "get_session", lambda sid: AgentSession(
        harness="claude", session_id=sid, cwd="/work", alive=True,
        tmux_session="target-pane:0.0",
    ))
    monkeypatch.setattr("moss.services.claude_headless.is_headless_session", lambda sid: False)
    monkeypatch.setattr("moss.agent_bridge.builtin.kill_session", lambda sid: {"success": True, "pid": 123})
    monkeypatch.setattr("moss.agent_bridge.builtin.kill_tmux_session", lambda name: stopped.append(name) or {"success": True})

    result = harness.kill_session("native-id").public()

    assert result["success"] is True
    assert result["tmuxSession"] == "target-pane"
    assert result["tmuxStopped"]["success"] is True
    assert stopped == ["target-pane"]


def test_claude_kill_fails_when_exact_tmux_stop_fails(monkeypatch):
    harness = ClaudeHarness()
    monkeypatch.setattr(harness, "get_session", lambda sid: AgentSession(
        harness="claude", session_id=sid, cwd="/work", alive=True,
        tmux_session="target-pane:0.0",
    ))
    monkeypatch.setattr("moss.services.claude_headless.is_headless_session", lambda sid: False)
    monkeypatch.setattr("moss.agent_bridge.builtin.kill_session", lambda sid: {"success": True, "pid": 123})
    monkeypatch.setattr("moss.agent_bridge.builtin.kill_tmux_session", lambda name: {"success": False, "error": "still alive"})

    result = harness.kill_session("native-id").public()

    assert result["success"] is False
    assert result["error"] == "still alive"


def test_claude_get_session_prefers_live_discovery_after_resume(monkeypatch):
    from moss.agent_bridge import builtin

    sid = "12345678-1234-1234-1234-123456789abc"
    monkeypatch.setattr(builtin, "discover_sessions", lambda: [{
        "sessionId": sid,
        "pid": 4321,
        "cwd": "/work/moss",
        "cwdShort": "moss",
        "alive": True,
        "kind": "interactive",
        "inTmux": "moss-resumed:0.0",
    }])
    monkeypatch.setattr(builtin, "get_session_metadata", lambda _sid: {
        "sessionId": sid,
        "pid": 1234,
        "cwd": "/work/moss",
        # Process registration files do not persist an alive field.
    })

    session = ClaudeHarness().get_session(sid)

    assert session is not None
    assert session.alive is True
    assert session.tmux_session == "moss-resumed:0.0"
    assert session.raw["pid"] == 4321


def test_codex_fork_waits_for_history_and_materializes_it_into_owner_home(tmp_path, monkeypatch):
    from moss import session_manager as sm
    from moss.agent_bridge import builtin

    sid = "22222222-2222-2222-2222-222222222222"
    source = tmp_path / "global" / "sessions" / "2026" / "08" / "06" / f"rollout-{sid}.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text('{"type":"session_meta","payload":{"id":"' + sid + '"}}\n', encoding="utf-8")
    owner_home = tmp_path / "owner"
    attempts = []
    captured = {}

    def resolve(_tmux):
        attempts.append(True)
        if len(attempts) == 1:
            return None
        return {"sessionId": sid, "jsonlPath": str(source), "cwd": str(tmp_path)}

    def fake_create(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {"success": True, "name": "child"}

    monkeypatch.setattr(CodexHarness, "_linked_jsonl_session_for_tmux", staticmethod(resolve))
    monkeypatch.setattr(builtin.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(sm, "owner_harness_home", lambda _owner, _harness: str(owner_home))
    monkeypatch.setattr(builtin, "create_tmux_session", fake_create)

    result = CodexHarness().create_session(AgentSessionCreate(
        cwd=str(tmp_path),
        owner_user_id="user:alice",
        fork_session_id="tmux:parent",
        fork_parent_session_id="tmux:parent",
    ))

    from pathlib import Path

    linked = Path(captured["kwargs"]["fork_source_jsonl_path"])
    assert linked.is_relative_to(owner_home / "sessions" / "moss-fork-sources")
    assert linked.name != source.name
    assert not (owner_home / "sessions" / "2026" / "08" / "06" / source.name).exists()
    assert result.success is True
    assert len(attempts) == 2
    assert linked.exists()
    assert not linked.is_symlink()
    assert json.loads(linked.read_text(encoding="utf-8"))["payload"]["id"] != sid
    assert captured["args"][8] == json.loads(linked.read_text())["payload"]["id"]
    assert captured["args"][9] == "tmux:parent"

    # A later fork gets a separate snapshot; neither launch aliases the parent.
    original = linked.read_bytes()
    source.write_text(source.read_text(encoding="utf-8") + '{"type":"event_msg"}\n', encoding="utf-8")
    second = CodexHarness().create_session(AgentSessionCreate(
        cwd=str(tmp_path), owner_user_id="user:alice",
        fork_session_id="tmux:parent", fork_parent_session_id="tmux:parent",
    ))
    second_path = Path(captured["kwargs"]["fork_source_jsonl_path"])
    assert second.success is True
    assert second_path != linked
    assert linked.read_bytes() == original
    assert [json.loads(line)["type"] for line in second_path.read_text().splitlines()] == [json.loads(line)["type"] for line in source.read_text().splitlines()]
    assert json.loads(second_path.read_text().splitlines()[0])["payload"]["id"] != sid


def test_codex_owner_history_replaces_legacy_symlink(tmp_path, monkeypatch):
    from moss import session_manager as sm

    sid = "33333333-3333-3333-3333-333333333333"
    source = tmp_path / "global" / "sessions" / "2026" / "08" / "06" / f"rollout-{sid}.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text('{"type":"session_meta","payload":{"id":"' + sid + '"}}\n', encoding="utf-8")
    owner_home = tmp_path / "owner"
    legacy = owner_home / "sessions" / "2026" / "08" / "06" / source.name
    legacy.parent.mkdir(parents=True)
    legacy.symlink_to(source)

    monkeypatch.setattr(sm, "owner_harness_home", lambda _owner, _harness: str(owner_home))

    result = sm.prepare_codex_owner_history(sid, {"jsonlPath": str(source)}, "user:alice")

    assert result["success"] is True
    assert result["materialized"] is True
    assert legacy.exists()
    assert not legacy.is_symlink()
    assert legacy.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


def test_codex_owner_history_refreshes_existing_copy_for_same_session(tmp_path, monkeypatch):
    from moss import session_manager as sm

    sid = "44444444-4444-4444-4444-444444444444"
    source = tmp_path / "global" / "sessions" / "2026" / "08" / "06" / f"rollout-{sid}.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text(
        '{"type":"session_meta","payload":{"id":"' + sid + '"}}\n{"type":"event_msg"}\n',
        encoding="utf-8",
    )
    owner_home = tmp_path / "owner"
    existing = owner_home / "sessions" / "2026" / "08" / "06" / source.name
    existing.parent.mkdir(parents=True)
    existing.write_text('{"type":"session_meta","payload":{"id":"' + sid + '"}}\n', encoding="utf-8")

    monkeypatch.setattr(sm, "owner_harness_home", lambda _owner, _harness: str(owner_home))

    result = sm.prepare_codex_owner_history(sid, {"jsonlPath": str(source)}, "user:alice")

    assert result["success"] is True
    assert result["materialized"] is True
    assert not existing.is_symlink()
    assert existing.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


def test_codex_owner_history_copy_fallback_is_real_file(tmp_path, monkeypatch):
    from moss import session_manager as sm

    sid = "55555555-5555-5555-5555-555555555555"
    source = tmp_path / "global" / "sessions" / "2026" / "08" / "06" / f"rollout-{sid}.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text('{"type":"session_meta","payload":{"id":"' + sid + '"}}\n', encoding="utf-8")
    owner_home = tmp_path / "owner"

    def no_hardlink(_source, _target):
        raise OSError("cross-device link")

    monkeypatch.setattr(sm, "owner_harness_home", lambda _owner, _harness: str(owner_home))
    monkeypatch.setattr(sm.os, "link", no_hardlink)

    result = sm.prepare_codex_owner_history(sid, {"jsonlPath": str(source)}, "user:alice")

    target = owner_home / "sessions" / "2026" / "08" / "06" / source.name
    assert result["success"] is True
    assert result["materialized"] is True
    assert result["materializedVia"] == "copy"
    assert target.exists()
    assert not target.is_symlink()
    assert target.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


def test_codex_tmux_idle_detects_working_spinner(monkeypatch):
    from moss.agent_bridge import builtin

    class Result:
        returncode = 0
        stdout = """
› Run the command
◦ Working (14s • esc to interrupt)
"""

    monkeypatch.setattr(builtin.subprocess, "run", lambda *args, **kwargs: Result())
    assert _codex_tmux_idle("verify") is False

    Result.stdout = "› Explain this codebase\n"
    assert _codex_tmux_idle("verify") is True


def test_parse_grok_pane_history_splits_terminal_transcript():
    pane = """
dev@node01 workspace $ bash '/root/.moss/launchers/moss_grok.sh'

 ┌                                                                                                       ┐
 │   ❯ hello                                                                                    8:53 PM  │
 └                                                                                                       ┘
     Hello! How can I help you today?                                                           8:53 PM

     Worked for 19s

  ╭─────────────────────────────────────────────────────────────────────────────────────────────────────╮
  │ ❯ Build anything                                                                                    │
  ╰────────────────────────────────────────────────────────────────────────────────────────── grok-4.5 ─╯

  Ctrl+e:collapse thinking  │  Space:prompt  │  Ctrl+x:shortcuts
"""

    messages = _parse_grok_pane_history(pane, session_key="moss_grok")

    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[0]["content"] == "hello"
    assert messages[1]["content"] == "Hello! How can I help you today?"
    assert all("Worked for" not in m["content"] for m in messages)


def test_parse_grok_pane_history_ignores_spinner_status():
    pane = """
     ❯ from webbridge delayed click, reply exactly DELAY_OK                                     9:06 PM

     ⠴ Waiting for response… 3.5s 3.5s ⇣18.2k [stop]

     DELAY_OK                                                                                   9:07 PM

     Worked for 8.9s
"""

    messages = _parse_grok_pane_history(pane, session_key="moss_grok")

    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["content"] == "DELAY_OK"


def test_harness_model_discovery_uses_latest_structured_marker(tmp_path):
    pi_path = tmp_path / "pi.jsonl"
    pi_path.write_text(
        "\n".join([
            json.dumps({"type": "model_change", "modelId": "old-model"}),
            json.dumps({"type": "message", "message": {"role": "assistant", "model": "new-model", "content": []}}),
        ]) + "\n",
        encoding="utf-8",
    )
    grok_path = tmp_path / "events.jsonl"
    grok_path.write_text(
        "\n".join([
            json.dumps({"type": "turn_started", "model_id": "grok-old"}),
            json.dumps({"type": "turn_started", "model_id": "grok-new"}),
        ]) + "\n",
        encoding="utf-8",
    )

    assert _latest_model_from_jsonl(str(pi_path), "pi") == "new-model"
    assert _latest_model_from_jsonl(str(grok_path), "grok") == "grok-new"


def test_node_registry_lease_and_ttl(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("moss.fleet.time.time", lambda: now[0])
    registry = NodeRegistry(ttl_seconds=10)

    lease = registry.register({"node_id": "worker-1", "base_url": "http://10.0.0.2:8601"})
    assert registry.get_node("worker-1")["status"] == "online"

    now[0] = 111.0
    assert registry.get_node("worker-1")["status"] == "offline"
    assert registry.heartbeat("worker-1", lease["lease_id"], {"harnesses": {"fake": {}}})
    assert registry.get_node("worker-1")["harnesses"] == {"fake": {}}


def test_validate_base_url_rejects_credentials():
    assert validate_base_url("http://host:8601/path") == "http://host:8601"
    try:
        validate_base_url("http://user:pass@host:8601")
    except ValueError as exc:
        assert "credentials" in str(exc)
    else:
        raise AssertionError("credentials should be rejected")


def test_fleet_hmac_identity(monkeypatch):
    monkeypatch.setenv("MOSS_CLUSTER_SECRET", "cluster-secret")
    user = CurrentUser("user:alice", "alice", True)
    headers = fleet_signature_headers(user, "POST", "/worker/v1/sessions/s1/send")
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/worker/v1/sessions/s1/send",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "server": ("worker", 8601),
        "scheme": "http",
        "query_string": b"",
    }

    assert fleet_user(Request(scope)) == user


def test_fleet_aggregate_enriches_global_session_ids(monkeypatch):
    runtime = FleetRuntime(_config(mode="controller"))
    async def list_nodes():
        return [
            {"node_id": "node-a", "name": "Node A", "base_url": "http://node-a:8601", "status": "online"},
            {"node_id": "node-b", "name": "Node B", "base_url": "http://node-b:8601", "status": "offline"},
        ]

    monkeypatch.setattr(runtime, "list_nodes", list_nodes)
    monkeypatch.setattr(fleet_api, "fleet_runtime", runtime)

    async def request_node(node, method, path, user, **kwargs):
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: [{"sessionId": "s1", "harness": "fake", "cwd": "/work"}],
        )

    monkeypatch.setattr(fleet_api, "_request_node", request_node)

    import asyncio

    result = asyncio.run(fleet_api._aggregate("/worker/v1/sessions", CurrentUser("user:a", "a"), "sessions"))

    assert result["sessions"][0]["globalSessionId"] == "node-a:fake:s1"
    assert result["sessions"][0]["fleetNodeName"] == "Node A"
    assert result["errors"] == [{"node_id": "node-b", "node_name": "Node B", "error": "offline"}]


def test_event_bus_replays_recent_events():
    import asyncio

    async def run():
        bus = EventBus()
        old = await bus.publish({"type": "old", "timestamp": 10.0})
        new = await bus.publish({"type": "new", "timestamp": 20.0})
        queue = await bus.subscribe(replay_since=old["timestamp"])
        replayed = await asyncio.wait_for(queue.get(), timeout=1)
        await bus.unsubscribe(queue)
        return old, new, replayed

    old, new, replayed = asyncio.run(run())

    assert old["id"]
    assert new["id"]
    assert replayed["type"] == "new"


def test_worker_event_visibility_respects_owner():
    alice = CurrentUser("user:alice", "alice", True)
    bob = CurrentUser("user:bob", "bob", True)
    admin = CurrentUser("user:root", "root", True, role="admin")

    assert worker_api._event_visible({"ownerUserId": "user:alice"}, alice)
    assert not worker_api._event_visible({"ownerUserId": "user:alice"}, bob)
    assert worker_api._event_visible({"ownerUserId": "user:alice"}, admin)
    assert worker_api._event_visible({"ownerUserId": "user:shared"}, bob)


def test_fleet_event_url_uses_worker_event_stream():
    url = fleet_api._node_events_ws_url(
        {"base_url": "https://node.example:8601", "node_id": "n1"},
        CurrentUser("user:Alice", "Alice", True),
        123.5,
    )

    assert url == "wss://node.example:8601/worker/v1/events/ws?user=Alice&since=123.5"


def test_fleet_aggregate_events_enriches_nodes(monkeypatch):
    runtime = FleetRuntime(_config(mode="controller"))

    async def list_nodes():
        return [
            {"node_id": "node-a", "name": "Node A", "base_url": "http://node-a:8601", "status": "online"},
            {"node_id": "node-b", "name": "Node B", "base_url": "http://node-b:8601", "status": "offline"},
        ]

    monkeypatch.setattr(runtime, "list_nodes", list_nodes)
    monkeypatch.setattr(fleet_api, "fleet_runtime", runtime)

    async def request_node(node, method, path, user, **kwargs):
        assert path == "/worker/v1/events"
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: [{
                "type": "session.completed",
                "sessionId": "s1",
                "localSessionId": "s1",
                "harness": "fake",
                "timestamp": 20.0,
            }],
        )

    monkeypatch.setattr(fleet_api, "_request_node", request_node)

    import asyncio

    result = asyncio.run(fleet_api._aggregate_events(CurrentUser("user:a", "a"), since=10.0))

    assert result["events"][0]["globalSessionId"] == "node-a:fake:s1"
    assert result["events"][0]["fleetNodeName"] == "Node A"
    assert result["errors"] == [{"node_id": "node-b", "node_name": "Node B", "error": "offline"}]


def test_fleet_local_global_send_routes_in_process(monkeypatch):
    runtime = FleetRuntime(_config(mode="controller"))
    monkeypatch.setattr(fleet_api, "fleet_runtime", runtime)
    monkeypatch.setattr(fleet_api, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid,
        "harness": harness,
        "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(fleet_api, "can_write_session", lambda meta, user: user.user_id == "user:alice")
    monkeypatch.setattr(fleet_api, "send_agent_message", lambda sid, msg, harness=None: {
        "success": True,
        "sessionId": sid,
        "message": msg,
        "harness": harness,
    })

    body = json.dumps({"message": "hello local"}).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/fleet/sessions/local:fake:s1/send",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-moss-username", b"alice"),
            (b"x-moss-user-id", b"user:alice"),
        ],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    import asyncio

    response = asyncio.run(fleet_api._route_global_session("local:fake:s1", Request(scope, receive), "POST", "/send"))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload == {"success": True, "sessionId": "s1", "message": "hello local", "harness": "fake"}


def test_cluster_peer_registry_persists_peers(monkeypatch, tmp_path):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "PEERS_PATH", tmp_path / "peers.json")

    peer = cluster_svc.upsert_peer({
        "node_id": "node-b",
        "name": "Node B",
        "base_url": "http://10.0.0.2:8602",
        "harnesses": {"codex": {}},
    })

    assert peer["node_id"] == "node-b"
    assert cluster_svc.get_peer("node-b")["base_url"] == "http://10.0.0.2:8602"
    nodes = cluster_svc.list_peers(include_self=True)
    assert [n["node_id"] for n in nodes] == ["node-a", "node-b"]


def test_cluster_node_rename_persists_aliases(monkeypatch, tmp_path):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "PEERS_PATH", tmp_path / "peers.json")
    cluster_svc.upsert_peer({"node_id": "node-b", "name": "Old B", "base_url": "http://10.0.0.2:8602"})

    peer = cluster_svc.set_node_name("node-b", "trainer-8gpu")
    self_node = cluster_svc.set_node_name("node-a", "local-a100")

    assert peer["name"] == "trainer-8gpu"
    assert cluster_svc.get_peer("node-b")["name"] == "trainer-8gpu"
    assert self_node["name"] == "local-a100"
    assert cluster_svc.local_node_record()["name"] == "local-a100"


def test_cluster_session_address_uses_advertise_url(monkeypatch):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_api, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "_node_aliases", lambda: {})

    item = cluster_api._with_node({"sessionId": "tmux:demo", "harness": "codex"})

    assert item["globalSessionId"] == "node-a:codex:tmux:demo"
    assert item["sessionAddress"] == "http://127.0.0.1:8601#codex:tmux%3Ademo"


def test_cluster_sessions_can_filter_single_peer(monkeypatch, tmp_path):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_api, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "PEERS_PATH", tmp_path / "peers.json")
    cluster_api._CLUSTER_SESSIONS_CACHE.clear()
    cluster_svc.upsert_peer({"node_id": "node-b", "name": "Node B", "base_url": "http://node-b:8602"})
    cluster_svc.upsert_peer({"node_id": "node-c", "name": "Node C", "base_url": "http://node-c:8602"})
    monkeypatch.setattr(cluster_api, "list_agent_sessions", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("local should not be fetched")))
    calls = []

    async def request_peer(peer, method, path, user, **kwargs):
        calls.append(peer["node_id"])
        return SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: [{"sessionId": "remote-1", "harness": "codex", "cwd": "/work"}],
        )

    monkeypatch.setattr(cluster_api, "_request_peer", request_peer)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/cluster/sessions",
        "headers": [(b"x-moss-username", b"alice"), (b"x-moss-user-id", b"user:alice")],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"node_id=node-b",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    import asyncio

    response = asyncio.run(cluster_api.cluster_sessions(Request(scope, receive), include_dead=True, harness="", node_id="node-b"))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert calls == ["node-b"]
    assert payload["sessions"][0]["fleetNodeId"] == "node-b"
    assert payload["sessions"][0]["sessionAddress"] == "http://node-b:8602#codex:remote-1"


def test_cluster_local_global_send_routes_in_process(monkeypatch):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_api, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_api, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid,
        "harness": harness,
        "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(cluster_api, "can_write_session", lambda meta, user: user.user_id == "user:alice")
    monkeypatch.setattr(cluster_api, "send_agent_message", lambda sid, msg, harness=None: {
        "success": True,
        "sessionId": sid,
        "message": msg,
        "harness": harness,
    })

    body = json.dumps({"message": "hello cluster"}).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/cluster/sessions/node-a:fake:s1/send",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-moss-username", b"alice"),
            (b"x-moss-user-id", b"user:alice"),
        ],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    import asyncio

    response = asyncio.run(cluster_api._route_global("node-a:fake:s1", Request(scope, receive), "POST", "/send"))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload == {"success": True, "sessionId": "s1", "message": "hello cluster", "harness": "fake"}


def test_cluster_remote_global_send_routes_to_peer(monkeypatch, tmp_path):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_api, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "PEERS_PATH", tmp_path / "peers.json")
    cluster_svc.upsert_peer({"node_id": "node-b", "base_url": "http://node-b:8602"})

    calls = []

    async def request_peer(peer, method, path, user, **kwargs):
        calls.append((peer, method, path, user, kwargs))
        return SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/json"},
            content=json.dumps({"success": True, "routed": path, "query": kwargs.get("query")}).encode(),
        )

    monkeypatch.setattr(cluster_api, "_request_peer", request_peer)

    body = json.dumps({"message": "hello remote"}).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/cluster/sessions/node-b:codex:tmux:demo/send",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-moss-username", b"alice"),
            (b"x-moss-user-id", b"user:alice"),
        ],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    import asyncio

    response = asyncio.run(cluster_api._route_global("node-b:codex:tmux:demo", Request(scope, receive), "POST", "/send"))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert calls[0][2] == "/worker/v1/sessions/tmux:demo/send"
    assert payload["query"] == "harness=codex"


def test_cluster_create_routes_to_requested_peer(monkeypatch, tmp_path):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_api, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "PEERS_PATH", tmp_path / "peers.json")
    cluster_svc.upsert_peer({"node_id": "node-b", "name": "Node B", "base_url": "http://node-b:8602"})

    calls = []

    async def request_peer(peer, method, path, user, **kwargs):
        calls.append((peer, method, path, user, kwargs))
        if method == "GET":
            return SimpleNamespace(
                status_code=200,
                headers={"content-type": "application/json"},
                json=lambda: [{
                    "sessionId": "real-uuid",
                    "localSessionId": "real-uuid",
                    "harness": "claude",
                    "tmuxSession": "demo:0.0",
                    "cwd": "/tmp",
                    "alive": True,
                }],
                text="",
            )
        return SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/json"},
            json=lambda: {"success": True, "name": "demo", "sessionId": "tmux:demo", "harness": "claude"},
            text="",
        )

    monkeypatch.setattr(cluster_api, "_request_peer", request_peer)

    body = json.dumps({"nodeId": "node-b", "agentType": "claude", "name": "demo", "workDir": "/tmp"}).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/cluster/sessions",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-moss-username", b"alice"),
            (b"x-moss-user-id", b"user:alice"),
        ],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    import asyncio

    response = asyncio.run(cluster_api.create_cluster_session(Request(scope, receive)))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert calls[0][1:3] == ("POST", "/worker/v1/sessions")
    assert payload["fleetNodeId"] == "node-b"
    assert payload["globalSessionId"] == "node-b:claude:real-uuid"
    assert payload["sessionAddress"] == "http://node-b:8602#claude:real-uuid"


def test_cluster_remote_global_delete_routes_to_peer(monkeypatch, tmp_path):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_api, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "PEERS_PATH", tmp_path / "peers.json")
    cluster_svc.upsert_peer({"node_id": "node-b", "base_url": "http://node-b:8602"})

    calls = []

    async def request_peer(peer, method, path, user, **kwargs):
        calls.append((peer, method, path, user, kwargs))
        return SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/json"},
            content=json.dumps({"success": True, "deleted": path, "query": kwargs.get("query")}).encode(),
        )

    monkeypatch.setattr(cluster_api, "_request_peer", request_peer)

    scope = {
        "type": "http",
        "method": "DELETE",
        "path": "/api/cluster/sessions/node-b:claude:tmux:demo",
        "headers": [
            (b"x-moss-username", b"alice"),
            (b"x-moss-user-id", b"user:alice"),
        ],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    import asyncio

    response = asyncio.run(cluster_api._route_global("node-b:claude:tmux:demo", Request(scope, receive), "DELETE", ""))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert calls[0][1:3] == ("DELETE", "/worker/v1/sessions/tmux:demo")
    assert payload["query"] == "harness=claude"


def test_cluster_join_remote_propagates_to_known_peers(monkeypatch, tmp_path):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_api, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "PEERS_PATH", tmp_path / "peers.json")
    post_urls = []

    class FakeResponse:
        status_code = 200
        text = ""

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json):
            post_urls.append(url)
            if url == "http://node-a:8602/api/cluster/join":
                return FakeResponse({
                    "success": True,
                    "node": {"node_id": "node-a", "base_url": "http://node-a:8602"},
                    "peers": [
                        {"node_id": "node-a", "base_url": "http://node-a:8602"},
                        {"node_id": "node-c", "base_url": "http://node-c:8602"},
                    ],
                })
            return FakeResponse({"success": True, "node": {"node_id": "node-c", "base_url": "http://node-c:8602"}})

    monkeypatch.setattr(cluster_api.httpx, "AsyncClient", FakeClient)

    body = json.dumps({"url": "http://node-a:8602"}).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/cluster/join-remote",
        "headers": [(b"content-type", b"application/json")],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    import asyncio

    response = asyncio.run(cluster_api.join_remote(Request(scope, receive)))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert post_urls == [
        "http://node-a:8602/api/cluster/join",
        "http://node-c:8602/api/cluster/join",
    ]
    assert payload["propagated"] == ["node-c"]


def test_cluster_join_script_is_curl_pipe_friendly(monkeypatch):
    runtime = FleetRuntime(_config(mode="standalone"))
    monkeypatch.setattr(cluster_api, "fleet_runtime", runtime)
    monkeypatch.setattr(cluster_svc, "fleet_runtime", runtime)

    script = cluster_api._join_script()

    assert "PEER_URL=http://127.0.0.1:8601" in script
    assert "python3.10" in script
    assert "/api/cluster/join-remote" in script
    assert "-m moss.cli cluster join" not in script
    assert " moss cluster join " not in script
    assert "does not expose /api/cluster/status" in script
    assert "/srv/shared-alice" not in script


def test_codex_harness_exposes_unmapped_tmux_sessions(monkeypatch):
    from moss.agent_bridge import builtin

    monkeypatch.setattr(builtin, "discover_codex_sessions", lambda force_refresh=False: [{
        "sessionId": "jsonl-session",
        "cwd": "/work/project",
        "cwdShort": "project",
        "alive": True,
        "kind": "codex",
        "inTmux": "mapped-codex",
        "messageCount": 3,
    }])
    monkeypatch.setattr(builtin, "list_tmux_sessions", lambda: [
        {"name": "mapped-codex", "cwd": "/work/project", "cwdShort": "project", "agentType": "codex", "activity": 10},
        {"name": "rio", "cwd": "/work/RIO", "cwdShort": "RIO", "agentType": "codex", "activity": 20},
        {"name": "not-agent", "cwd": "/work/nope", "cwdShort": "nope", "agentType": None, "activity": 30},
    ])

    sessions = CodexHarness().discover_sessions()

    ids = {session.session_id for session in sessions}
    assert "jsonl-session" in ids
    assert "tmux:rio" in ids
    assert "tmux:mapped-codex" not in ids
    tmux_session = next(session for session in sessions if session.session_id == "tmux:rio")
    assert tmux_session.tmux_session == "rio"
    assert tmux_session.cwd == "/work/RIO"


def test_codex_harness_tmux_history_prefers_linked_jsonl(monkeypatch):
    from moss.agent_bridge import builtin

    monkeypatch.setattr(builtin, "list_tmux_sessions", lambda: [{
        "name": "unit-rio",
        "cwd": "/work/RIO",
        "cwdShort": "RIO",
        "agentType": "codex",
        "activity": 20,
    }])
    monkeypatch.setattr(builtin, "discover_codex_sessions", lambda force_refresh=False: [{
        "sessionId": "real-jsonl-session",
        "cwd": "/work/RIO",
        "cwdShort": "RIO",
        "alive": True,
        "kind": "codex",
        "inTmux": "unit-rio",
        "jsonlPath": "/tmp/rio.jsonl",
    }])
    history_calls = []
    monkeypatch.setattr(builtin, "parse_codex_history", lambda path, limit, offset=0: history_calls.append((path, limit, offset)) or [
        {"role": "user", "content": f"from {path}"},
        {"role": "assistant", "content": "full history"},
    ])

    history = CodexHarness().get_history("tmux:unit-rio", limit=50, offset=25)

    assert history is not None
    assert history.session_id == "real-jsonl-session"
    assert history.cwd == "/work/RIO"
    assert [m["content"] for m in history.messages] == ["from /tmp/rio.jsonl", "full history"]
    assert history_calls == [("/tmp/rio.jsonl", 50, 25)]


def test_codex_harness_sends_to_tmux_fallback(monkeypatch):
    from moss.agent_bridge import builtin
    from moss import session_manager as sm

    calls = []
    def discover(force_refresh=False):
        discover._unmapped_targets = {"rio": "/work/RIO"}
        discover._target_metadata = {"rio": {"tmuxPaneId": "%220"}}
        return []
    monkeypatch.setattr(builtin, "discover_codex_sessions", discover)
    monkeypatch.setattr(builtin, "list_tmux_sessions", lambda: [
        {"name": "rio", "cwd": "/work/RIO", "cwdShort": "RIO", "agentType": "codex", "activity": 20},
    ])

    def fake_run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm.time, "sleep", lambda _seconds: None)

    result = CodexHarness().send_message("tmux:rio", "hello from moss")

    assert result.success
    assert result.data["tmuxSession"] == "%220"
    assert calls[1] == ["tmux", "send-keys", "-t", "%220", "C-a", "C-k", "C-u"]
    assert calls[1][:4] == ["tmux", "send-keys", "-t", "%220"]
    assert ["tmux", "send-keys", "-t", "%220", "Enter"] in calls


def test_codex_harness_live_fork_prefers_tmux_over_inherited_headless_metadata(monkeypatch):
    from moss.agent_bridge import builtin
    from moss.services import codex_headless

    sent = []
    monkeypatch.setattr(CodexHarness, "_input_target", lambda *_args: "%221")
    monkeypatch.setattr(builtin, "find_codex_tmux_for_session", lambda _sid: "fork-pane")
    monkeypatch.setattr(codex_headless, "is_headless_session", lambda _sid: True)
    monkeypatch.setattr(
        builtin,
        "send_tmux_prompt",
        lambda name, message: sent.append((name, message)) or {"success": True, "method": "tmux"},
    )
    monkeypatch.setattr(
        codex_headless,
        "send_message",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not route live fork to headless")),
    )
    monkeypatch.setattr(CodexHarness, "get_session", lambda *_args: SimpleNamespace(alive=True, raw={}, tmux_session="fork-pane"))

    result = CodexHarness().send_message("01a13423-2f4e-7911-9cb7-ee6050bd57a3", "hello fork")

    assert result.success
    assert result.data["tmuxSession"] == "%221"
    assert sent == [("%221", "hello fork")]


def test_codex_harness_sends_long_prompt_with_tmux_buffer(monkeypatch):
    from moss.agent_bridge import builtin
    from moss import session_manager as sm

    calls = []
    inputs = []
    def discover(force_refresh=False):
        discover._unmapped_targets = {"rio": "/work/RIO"}
        discover._target_metadata = {"rio": {"tmuxPaneId": "%220"}}
        return []
    monkeypatch.setattr(builtin, "discover_codex_sessions", discover)
    monkeypatch.setattr(builtin, "list_tmux_sessions", lambda: [
        {"name": "rio", "cwd": "/work/RIO", "cwdShort": "RIO", "agentType": "codex", "activity": 20},
    ])

    def fake_run(args, **kwargs):
        calls.append(args)
        if "input" in kwargs:
            inputs.append(kwargs["input"])
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm.time, "sleep", lambda _seconds: None)

    long_prompt = "please inspect " + ("very-long-context " * 300)
    result = CodexHarness().send_message("tmux:rio", long_prompt)

    assert result.success
    assert result.data["method"] == "tmux-paste-buffer"
    assert calls[1] == ["tmux", "send-keys", "-t", "%220", "C-a", "C-k", "C-u"]
    assert calls[0][:3] == ["tmux", "load-buffer", "-b"]
    assert calls[0][-1] == "-"
    assert calls[2][0:2] == ["tmux", "paste-buffer"]
    assert "-t" in calls[2] and calls[2][calls[2].index("-t") + 1] == "%220"
    assert "-d" in calls[2]
    assert ["tmux", "send-keys", "-t", "%220", "Enter"] in calls
    assert inputs and len(inputs[0]) > 2048


def test_codex_stale_uuid_cannot_send_or_close_a_rotated_window(monkeypatch):
    from moss.agent_bridge import builtin

    old = "12345678-1234-1234-1234-123456789abc"
    def discover(force_refresh=False):
        assert force_refresh
        return [{"sessionId": "22345678-1234-1234-1234-123456789abc",
                 "alive": True, "inTmux": "shared:7", "tmuxPaneId": "%220"}]
    monkeypatch.setattr(builtin, "discover_codex_sessions", discover)
    monkeypatch.setattr(builtin, "get_codex_session_metadata", lambda sid: {
        "sessionId": sid, "alive": False, "inTmux": None,
    })
    monkeypatch.setattr(builtin, "kill_tmux_session", lambda *_: pytest.fail("must not close a stale UUID"))
    monkeypatch.setattr(builtin, "send_tmux_prompt", lambda *_: pytest.fail("must not send to a stale UUID"))
    monkeypatch.setattr(CodexHarness, "get_session", lambda *_: SimpleNamespace(alive=False))
    assert not CodexHarness().send_message(old, "stale").success
    assert not CodexHarness().kill_session(old).success


