"""HTTP surface for manual session groups.

Covers the round trip the sidebar drag-and-drop relies on: create, drag in
(add member), drag out (delete member), rename/reorder, and delete.
"""

import os

os.environ.setdefault("MOSS_DISABLE_BACKGROUND_TASKS", "1")
os.environ.setdefault("MOSS_SIDECAR_SCHEDULER_ENABLED", "0")
os.environ.setdefault("MOSS_FINISH_GUARD_ENABLED", "0")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from moss import ownership  # noqa: E402
from moss.api import agent as agent_api  # noqa: E402
from moss.app import app  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    with TestClient(app) as c:
        yield c


def _create(client, name="Group"):
    resp = client.post("/api/auth/session-groups", json={"name": name})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    return body["group"]


def test_groups_start_empty(client):
    resp = client.get("/api/auth/session-groups")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "groups": [], "forkFamilies": []}


def test_agent_context_returns_dynamic_sidebar_group(client, monkeypatch):
    group = _create(client, "project-a")
    key = "local:claude:native-123"
    client.post(f"/api/auth/session-groups/{group['id']}/members", json={"key": key})
    monkeypatch.setattr(agent_api, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid, "localSessionId": sid, "globalSessionId": key,
        "harness": "claude", "ownerUserId": "user:shared", "cwd": "/tmp",
    })

    body = client.get("/api/agent/sessions/native-123/context?harness=claude").json()

    assert body["success"] is True
    assert body["identity"]["globalSessionId"] == key
    assert body["group"]["name"] == "project-a"
    assert body["groups"][0]["id"] == group["id"]


def test_create_then_list_round_trip(client):
    group = _create(client, "Paper work")

    listed = client.get("/api/auth/session-groups").json()["groups"]

    assert [g["id"] for g in listed] == [group["id"]]
    assert listed[0]["name"] == "Paper work"
    assert listed[0]["members"] == []


def test_drag_session_in_and_back_out(client):
    group = _create(client)

    added = client.post(
        f"/api/auth/session-groups/{group['id']}/members", json={"key": "local:pi:abc"}
    )
    assert added.status_code == 200
    assert added.json()["groups"][0]["members"] == ["local:pi:abc"]

    removed = client.delete(f"/api/auth/session-groups/{group['id']}/members/local:pi:abc")
    assert removed.status_code == 200
    assert removed.json()["groups"][0]["members"] == []


def test_member_key_with_slashes_survives_path_encoding(client):
    """Session keys embed cwd-ish ids; the route must accept path separators."""
    group = _create(client)
    key = "local:pi:/root/paddlejob/work--dota--:01a0"

    client.post(f"/api/auth/session-groups/{group['id']}/members", json={"key": key})
    listed = client.get("/api/auth/session-groups").json()["groups"]
    assert listed[0]["members"] == [key]

    removed = client.delete(f"/api/auth/session-groups/{group['id']}/members/{key}")
    assert removed.json()["groups"][0]["members"] == []


def test_dash_group_id_removes_from_any_group(client):
    group = _create(client)
    client.post(f"/api/auth/session-groups/{group['id']}/members", json={"key": "k1"})

    removed = client.delete("/api/auth/session-groups/-/members/k1")

    assert removed.status_code == 200
    assert removed.json()["groups"][0]["members"] == []


def test_moving_a_session_between_groups_is_exclusive(client):
    first = _create(client, "First")
    second = _create(client, "Second")

    client.post(f"/api/auth/session-groups/{first['id']}/members", json={"key": "k1"})
    groups = client.post(
        f"/api/auth/session-groups/{second['id']}/members", json={"key": "k1"}
    ).json()["groups"]

    by_id = {g["id"]: g for g in groups}
    assert by_id[first["id"]]["members"] == []
    assert by_id[second["id"]]["members"] == ["k1"]


def test_add_member_to_unknown_group_is_404(client):
    resp = client.post("/api/auth/session-groups/grp_nope/members", json={"key": "k1"})
    assert resp.status_code == 404
    assert resp.json()["ok"] is False


def test_add_member_without_key_is_400(client):
    group = _create(client)
    resp = client.post(f"/api/auth/session-groups/{group['id']}/members", json={"key": "  "})
    assert resp.status_code == 400
    assert resp.json()["ok"] is False


def test_patch_renames_without_touching_members(client):
    group = _create(client, "Old")
    client.post(f"/api/auth/session-groups/{group['id']}/members", json={"key": "k1"})

    resp = client.patch(f"/api/auth/session-groups/{group['id']}", json={"name": "New"})

    assert resp.status_code == 200
    assert resp.json()["group"]["name"] == "New"
    assert resp.json()["group"]["members"] == ["k1"]


def test_patch_collapsed_persists_for_the_sidebar(client):
    group = _create(client)
    client.patch(f"/api/auth/session-groups/{group['id']}", json={"collapsed": True})
    assert client.get("/api/auth/session-groups").json()["groups"][0]["collapsed"] is True


def test_patch_order_reorders_groups(client):
    _create(client, "First")
    _create(client, "Second")
    third = _create(client, "Third")

    groups = client.patch(
        f"/api/auth/session-groups/{third['id']}", json={"order": 0}
    ).json()["groups"]

    assert [g["name"] for g in groups] == ["Third", "First", "Second"]


def test_patch_unknown_group_is_404(client):
    resp = client.patch("/api/auth/session-groups/grp_nope", json={"name": "x"})
    assert resp.status_code == 404


def test_archive_and_restore_whole_group(client):
    group = _create(client, "Project")
    for key in ("local:claude:a", "local:codex:b"):
        client.post(f"/api/auth/session-groups/{group['id']}/members", json={"key": key})

    archived = client.post(f"/api/auth/session-groups/{group['id']}/archive")

    assert archived.status_code == 200
    body = archived.json()
    assert body["ok"] is True
    assert body["group"]["archivedAt"] > 0
    assert {item["key"] for item in body["archives"]} == {"local:claude:a", "local:codex:b"}

    restored = client.post(f"/api/auth/session-groups/{group['id']}/restore")

    assert restored.status_code == 200
    assert restored.json()["group"]["archivedAt"] == 0
    assert restored.json()["archives"] == []
    assert restored.json()["group"]["members"] == ["local:claude:a", "local:codex:b"]


def test_archive_unknown_group_is_404(client):
    assert client.post("/api/auth/session-groups/grp_nope/archive").status_code == 404
    assert client.post("/api/auth/session-groups/grp_nope/restore").status_code == 404


def test_delete_group_keeps_the_rest(client):
    keep = _create(client, "Keep")
    drop = _create(client, "Drop")

    resp = client.delete(f"/api/auth/session-groups/{drop['id']}")

    assert resp.status_code == 200
    assert [g["id"] for g in resp.json()["groups"]] == [keep["id"]]


def test_group_endpoints_do_not_disturb_pins(client):
    """Groups live beside pins in one state file; writes must not clobber them."""
    client.post("/api/auth/session-pins", json={"key": "pinned-1", "title": "Pinned"})
    group = _create(client)
    client.post(f"/api/auth/session-groups/{group['id']}/members", json={"key": "pinned-1"})

    pins = client.get("/api/auth/session-pins").json()["pins"]
    assert [p["key"] for p in pins] == ["pinned-1"]
