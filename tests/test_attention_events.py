from fastapi.testclient import TestClient

from moss.app import app
from moss.services import attention_events


def _append(owner="user:alice", source_id="evt-1", **overrides):
    values = {
        "owner_id": owner,
        "source": "harness:codex",
        "source_event_id": source_id,
        "event_type": "run.succeeded",
        "reason": "succeeded_unread",
        "evidence_level": "observed",
        "session_id": "session-a",
        "occurred_at": "2026-08-06T01:00:00+00:00",
    }
    values.update(overrides)
    return attention_events.append_event(**values)


def test_attention_ledger_deduplicates_and_is_owner_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(attention_events, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    first, created = _append()
    duplicate, duplicate_created = _append(title="must not overwrite")
    _append(owner="user:bob", source_id="evt-1")

    assert created is True
    assert duplicate_created is False
    assert duplicate["event_id"] == first["event_id"]
    assert duplicate["title"] == ""
    assert [item["event_id"] for item in attention_events.list_attention("user:alice")["items"]] == [first["event_id"]]
    assert len(attention_events.list_attention("user:bob")["items"]) == 1


def test_attention_projection_orders_by_reason_then_oldest_and_detects_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(attention_events, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    success, _ = _append(source_id="success", source_seq=1)
    failed, _ = _append(
        source_id="failed", source_seq=3, event_type="run.failed", reason="failed",
        occurred_at="2026-08-06T03:00:00+00:00",
    )
    permission, _ = _append(
        source_id="permission", source_seq=4, event_type="permission.requested", reason="permission",
        evidence_level="confirmed", occurred_at="2026-08-06T04:00:00+00:00",
    )

    items = attention_events.list_attention("user:alice")["items"]
    assert [item["event_id"] for item in items] == [permission["event_id"], failed["event_id"], success["event_id"]]
    assert next(item for item in items if item["event_id"] == failed["event_id"])["source_gap"] is True
    assert next(item for item in items if item["event_id"] == permission["event_id"])["source_gap"] is False


def test_read_resolve_snooze_and_reopen_are_independent(tmp_path, monkeypatch):
    monkeypatch.setattr(attention_events, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    event, _ = _append()

    attention_events.set_item_state("user:alice", event["event_id"], read=True)
    assert attention_events.list_attention("user:alice")["items"] == []
    assert len(attention_events.list_attention("user:alice", include_read=True)["items"]) == 1

    attention_events.set_item_state("user:alice", event["event_id"], resolved=True, snoozed_until="2099-01-01T00:00:00+00:00")
    assert attention_events.list_attention("user:alice", include_read=True, include_resolved=True)["items"] == []
    visible = attention_events.list_attention(
        "user:alice", include_read=True, include_resolved=True, include_snoozed=True
    )["items"]
    assert visible[0]["read_at"] and visible[0]["resolved_at"] and visible[0]["snoozed_until"]

    attention_events.set_item_state(
        "user:alice", event["event_id"], read=False, resolved=False, snoozed_until=""
    )
    reopened = attention_events.list_attention("user:alice")["items"]
    assert [item["event_id"] for item in reopened] == [event["event_id"]]


def test_read_keeps_unresolved_actionable_item_in_focus(tmp_path, monkeypatch):
    monkeypatch.setattr(attention_events, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    event, _ = _append(
        source_id="permission", event_type="permission.requested", reason="permission",
        evidence_level="confirmed",
    )

    attention_events.set_item_state("user:alice", event["event_id"], read=True)
    visible = attention_events.list_attention("user:alice")["items"]
    assert visible[0]["event_id"] == event["event_id"]
    assert visible[0]["read_at"]

    attention_events.set_item_state("user:alice", event["event_id"], resolved=True)
    assert attention_events.list_attention("user:alice")["items"] == []


def test_rebuild_preserves_ledger_and_user_state(tmp_path, monkeypatch):
    monkeypatch.setattr(attention_events, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    event, _ = _append()
    attention_events.set_item_state("user:alice", event["event_id"], read=True)

    rebuilt = attention_events.rebuild_projection("user:alice")
    projection = attention_events.list_attention("user:alice", include_read=True)

    assert rebuilt["eventCount"] == 1
    assert rebuilt["projectorVersion"] == attention_events.PROJECTOR_VERSION
    assert projection["rebuiltAt"] == rebuilt["rebuiltAt"]
    assert projection["items"][0]["read_at"]


def test_attention_api_validates_owner_and_exercises_state_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setattr(attention_events, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    client = TestClient(app)
    headers = {"X-MOSS-User-Id": "user:alice", "X-MOSS-Username": "alice"}
    payload = {
        "source": "sidecar",
        "sourceEventId": "job-1:done",
        "eventType": "sidecar.completed",
        "reason": "sidecar_unread",
        "evidenceLevel": "confirmed",
        "sessionId": "parent-1",
        "title": "Research ready",
    }

    created = client.post("/api/attention/events", headers=headers, json=payload)
    assert created.status_code == 201
    event_id = created.json()["event"]["event_id"]
    assert client.post("/api/attention/events", headers=headers, json=payload).json()["created"] is False
    assert client.get("/api/attention", headers=headers).json()["items"][0]["event_id"] == event_id
    assert client.get("/api/attention", headers={"X-MOSS-User-Id": "user:bob", "X-MOSS-Username": "bob"}).json()["items"] == []

    changed = client.patch(f"/api/attention/{event_id}", headers=headers, json={"read": True})
    assert changed.status_code == 200
    assert client.get("/api/attention", headers=headers).json()["items"] == []
    assert client.get("/api/attention?includeRead=true", headers=headers).json()["items"][0]["read_at"]
    assert client.patch(
        f"/api/attention/{event_id}",
        headers={"X-MOSS-User-Id": "user:bob", "X-MOSS-Username": "bob"},
        json={"resolved": True},
    ).status_code == 404
    assert client.post("/api/attention/rebuild", headers=headers).json()["eventCount"] == 1


def test_attention_projection_exposes_version_priority_and_gap_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(attention_events, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    _append(source_id="gap", source_seq=2, adapter_version="codex-1", correlation_id="run-group")

    projection = attention_events.list_attention("user:alice")
    item = projection["items"][0]
    assert projection["eventSchemaVersion"] == attention_events.EVENT_SCHEMA_VERSION
    assert projection["gapCount"] == 1
    assert item["priority"] == 10
    assert item["schema_version"] == attention_events.EVENT_SCHEMA_VERSION
    assert item["adapter_version"] == "codex-1"
    assert item["correlation_id"] == "run-group"
    assert item["observed_at"]


def test_attention_api_rejects_untrusted_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(attention_events, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    response = TestClient(app).post(
        "/api/attention/events",
        headers={"X-MOSS-User-Id": "user:alice", "X-MOSS-Username": "alice"},
        json={
            "source": "model-text", "sourceEventId": "guess-1", "eventType": "text.guess",
            "reason": "needs_reply", "evidenceLevel": "reported",
        },
    )
    assert response.status_code == 400
    assert "unsupported attention reason" in response.json()["error"]


def test_idle_cleanup_action_kills_owned_session_and_resolves_item(tmp_path, monkeypatch):
    monkeypatch.setattr(attention_events, "_DB_PATH", str(tmp_path / "attention.sqlite3"))
    event, _ = _append(
        source_id="idle-cleanup", event_type="session.idle_cleanup", reason="waiting_user",
        payload={"action": "kill_idle_session", "harness": "codex"},
    )
    calls = []
    monkeypatch.setattr("moss.api.attention.kill_agent_session", lambda sid, user, harness: calls.append((sid, user.user_id, harness)) or {"success": True})
    client = TestClient(app)
    headers = {"X-MOSS-User-Id": "user:alice", "X-MOSS-Username": "alice"}

    response = client.post(f"/api/attention/{event['event_id']}/action", headers=headers, json={"action": "kill"})

    assert response.status_code == 200
    assert calls == [("session-a", "user:alice", "codex")]
    assert attention_events.list_attention("user:alice")["items"] == []
