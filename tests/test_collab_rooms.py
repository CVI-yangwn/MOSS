import asyncio
import json

from starlette.requests import Request

from moss import collab_rooms, ownership
from moss.api import collab as collab_api
from moss.auth import CurrentUser


def _request(username: str = "alice", user_id: str = "user:alice") -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [
            (b"x-moss-username", username.encode()),
            (b"x-moss-user-id", user_id.encode()),
        ],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def test_collab_rooms_are_user_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))

    body = collab_api.RoomCreateBody(name="rio collect")
    response = asyncio.run(collab_api.create_collab_room(body, _request()))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload["room"]["name"] == "rio collect"
    assert len(collab_rooms.list_rooms(CurrentUser("user:alice", "alice", True))) == 1

    bob_rooms = asyncio.run(collab_api.list_collab_rooms(_request(username="bob", user_id="user:bob")))
    assert json.loads(bob_rooms.body)["rooms"] == []


def test_collab_room_snapshot_and_share_link(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))

    meta = {
        "sessionId": "tmux:rio",
        "harness": "codex",
        "ownerUserId": "user:alice",
        "cwdShort": "rio",
        "cwd": "/tmp/rio",
    }
    history = {
        "success": True,
        "messages": [
            {"role": "user", "content": "work on rio"},
            {"role": "assistant", "content": "rio done"},
        ],
    }

    monkeypatch.setattr(collab_api, "get_agent_session", lambda sid, harness=None: meta)
    monkeypatch.setattr(collab_api, "get_agent_status", lambda sid, harness=None: {"success": True, "waiting": True})
    monkeypatch.setattr(collab_api, "get_agent_history", lambda sid, limit=20, offset=0, harness=None: history)

    create = asyncio.run(collab_api.create_collab_room(collab_api.RoomCreateBody(name="team"), _request()))
    room_id = json.loads(create.body)["room"]["roomId"]

    member = collab_api.RoomMemberBody(key="local:codex:tmux:rio", sessionId="tmux:rio", harness="codex", title="rio")
    add = asyncio.run(collab_api.add_collab_room_member(room_id, member, _request()))
    assert add.status_code == 200

    snapshot = asyncio.run(collab_api.collab_room_snapshot(room_id, _request(), limit=10))
    payload = json.loads(snapshot.body)
    assert payload["members"][0]["history"]["messages"][1]["content"] == "rio done"

    link_resp = asyncio.run(collab_api.create_collab_room_link(room_id, collab_api.RoomShareBody(frozen=True), _request()))
    token = json.loads(link_resp.body)["link"]["token"]
    shared = asyncio.run(collab_api.collab_room_share_snapshot(token, limit=10))
    assert json.loads(shared.body)["frozen"] is True


def test_tmux_only_room_member_gets_agent_session_id(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    user = CurrentUser("user:alice", "alice", True)

    room = collab_rooms.create_room(user, "tmux room", [{
        "key": "local:pi:tmux:pi-demo",
        "harness": "pi",
        "tmuxSession": "pi-demo",
        "title": "pi-demo",
    }])

    assert room["members"][0]["sessionId"] == "tmux:pi-demo"
    assert room["members"][0]["localSessionId"] == "tmux:pi-demo"


def test_collab_room_send_broadcasts_with_room_envelope(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(collab_api, "can_write_session", lambda meta, user: True)

    sent = []
    records = []

    def fake_send(session_id, message, harness=None):
        sent.append((session_id, message, harness))
        return {"success": True}

    def fake_add_message(**kwargs):
        records.append(kwargs)
        return {"message_id": f"mail-{len(records)}"}

    monkeypatch.setattr(collab_api, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid,
        "harness": harness or "codex",
        "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(collab_api, "send_agent_message", fake_send)
    monkeypatch.setattr(collab_api, "add_message", fake_add_message)

    members = [
        {"key": "local:codex:a", "sessionId": "a", "harness": "codex", "title": "a"},
        {"key": "local:codex:b", "sessionId": "b", "harness": "codex", "title": "b"},
        {"key": "local:codex:c", "sessionId": "c", "harness": "codex", "title": "c"},
    ]
    create = asyncio.run(collab_api.create_collab_room(collab_api.RoomCreateBody(name="bus", members=members), _request()))
    room_id = json.loads(create.body)["room"]["roomId"]

    body = collab_api.RoomSendBody(message="please coordinate", fromMemberKey="local:codex:a", requestId="req-room-1")
    response = asyncio.run(collab_api.send_collab_room_message(room_id, body, _request()))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload["success"] is True
    assert payload["delivered"] == 2
    assert [item[0] for item in sent] == ["b", "c"]
    assert "MOSS room=" + room_id in sent[0][1]
    assert "message=req-room-1" in sent[0][1]
    assert "from=a" in sent[0][1]
    assert "fromMember=local:codex:a" in sent[0][1]
    assert "to=b" in sent[0][1]
    assert sent[0][1].endswith("\nplease coordinate")
    assert records[0]["sender_session_id"] == "a"
    assert records[0]["recipient_session_id"] == "b"
    assert records[0]["reply_to"] == room_id
    assert records[0]["status"] == "delivered"


def test_collab_room_send_falls_back_to_human_sender_for_unknown_member(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(collab_api, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid, "harness": harness or "codex", "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(collab_api, "can_write_session", lambda meta, user: True)
    sent = []
    monkeypatch.setattr(collab_api, "send_agent_message", lambda sid, text, harness=None: (
        sent.append((sid, text, harness)) or {"success": True}
    ))
    create = asyncio.run(collab_api.create_collab_room(
        collab_api.RoomCreateBody(name="bus", members=[
            {"key": "local:codex:a", "sessionId": "a", "harness": "codex", "title": "a"},
            {"key": "local:codex:b", "sessionId": "b", "harness": "codex", "title": "b"},
        ]),
        _request(),
    ))
    room_id = json.loads(create.body)["room"]["roomId"]

    body = collab_api.RoomSendBody(message="hello", fromMemberKey="missing")
    response = asyncio.run(collab_api.send_collab_room_message(room_id, body, _request()))

    assert response.status_code == 200
    payload = json.loads(response.body)
    assert payload["delivered"] == 2
    assert all("from=human:user:alice" in item[1] for item in sent)


def test_collab_room_send_checks_target_write_permission(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(collab_api, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid,
        "harness": harness or "codex",
        "ownerUserId": "user:alice" if sid == "b" else "user:bob",
    })
    monkeypatch.setattr(collab_api, "can_write_session", lambda meta, user: meta.get("ownerUserId") == user.user_id)

    sent = []
    records = []
    monkeypatch.setattr(collab_api, "send_agent_message", lambda sid, msg, harness=None: sent.append((sid, msg, harness)) or {"success": True})
    monkeypatch.setattr(collab_api, "add_message", lambda **kwargs: records.append(kwargs) or {"message_id": f"mail-{len(records)}"})

    create = asyncio.run(collab_api.create_collab_room(
        collab_api.RoomCreateBody(name="bus", members=[
            {"key": "local:codex:a", "sessionId": "a", "harness": "codex", "title": "a"},
            {"key": "local:codex:b", "sessionId": "b", "harness": "codex", "title": "b"},
            {"key": "local:codex:c", "sessionId": "c", "harness": "codex", "title": "c"},
        ]),
        _request(),
    ))
    room_id = json.loads(create.body)["room"]["roomId"]

    response = asyncio.run(collab_api.send_collab_room_message(
        room_id,
        collab_api.RoomSendBody(message="hello", fromMemberKey="local:codex:a"),
        _request(),
    ))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload["success"] is False
    assert payload["delivered"] == 1
    assert payload["failed"] == 1
    assert [item[0] for item in sent] == ["b"]
    assert [record["status"] for record in records] == ["delivered", "failed"]
