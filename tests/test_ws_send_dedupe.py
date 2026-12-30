import asyncio
import json
import threading
import time
from pathlib import Path

from moss.api import agent as agent_api
from moss.services import send_dedupe


def setup_function():
    with send_dedupe._LOCK:
        send_dedupe._ENTRIES.clear()


def keys(user="user:alice", session="session-1", message="hello", message_id="msg-1"):
    return send_dedupe.keys(user, session, "claude", message, message_id)


def test_send_claim_dedupes_same_client_id():
    accepted, _ = send_dedupe.claim(keys())
    duplicate, result = send_dedupe.claim(keys())
    assert accepted is True
    assert duplicate is False
    assert result == {"success": True, "status": "queued", "deduped": True}


def test_send_claim_dedupes_same_text_across_client_ids():
    assert send_dedupe.claim(keys(message_id="msg-1"))[0] is True
    assert send_dedupe.claim(keys(message_id="msg-2"))[0] is False


def test_send_claim_keeps_sessions_and_users_isolated():
    assert send_dedupe.claim(keys())[0] is True
    assert send_dedupe.claim(keys(session="session-2"))[0] is True
    assert send_dedupe.claim(keys(user="user:bob"))[0] is True


def test_websocket_and_http_share_one_claim_store():
    shared = keys(message_id="cross-transport-id")
    assert send_dedupe.claim(shared)[0] is True  # WebSocket reserves first.
    send_dedupe.complete(shared, {"success": True, "method": "websocket"})
    accepted, result = send_dedupe.claim(shared)  # HTTP fallback races later.
    assert accepted is False
    assert result == {"success": True, "method": "websocket", "deduped": True}


def test_send_claim_is_atomic_under_concurrency():
    barrier = threading.Barrier(8)
    results = []

    def claim():
        barrier.wait()
        results.append(send_dedupe.claim(keys())[0])

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 1
    assert results.count(False) == 7


def test_send_claim_does_not_evict_inflight_reservations(monkeypatch):
    monkeypatch.setattr(send_dedupe, "_MAX_ENTRIES", 2)
    first = keys(session="session-1")
    second = keys(session="session-2")
    assert send_dedupe.claim(first)[0] is True
    assert send_dedupe.claim(second)[0] is True
    assert send_dedupe.claim(first)[0] is False


def test_send_claim_expires_and_failed_delivery_can_release(monkeypatch):
    monkeypatch.setattr(send_dedupe, "_TTL_SECONDS", 0.01)
    first = keys(message_id="msg-1")
    assert send_dedupe.claim(first)[0] is True
    time.sleep(0.02)
    second = keys(message_id="msg-2")
    assert send_dedupe.claim(second)[0] is True
    send_dedupe.release(second)
    assert send_dedupe.claim(keys(message_id="msg-3"))[0] is True


def test_http_concurrent_duplicate_only_delivers_once(monkeypatch):
    calls = []
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(agent_api, "get_agent_session", lambda sid, harness="": {
        "sessionId": sid, "harness": "claude", "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_api, "can_write_session", lambda meta, user: True)
    monkeypatch.setattr(agent_api, "add_message", lambda **kwargs: {"message_id": "mail-1"})

    def fake_send(*args):
        calls.append(args)
        entered.set()
        release.wait(2)
        return {"success": True, "status": "queued"}

    monkeypatch.setattr(agent_api, "send_agent_message", fake_send)

    async def scenario():
        first = asyncio.create_task(agent_api.send(
            "session-1", _request({"message": "hello", "clientMessageId": "msg-1"}), "claude"
        ))
        await asyncio.to_thread(entered.wait, 1)
        second = await agent_api.send(
            "session-1", _request({"message": "hello", "clientMessageId": "msg-1"}), "claude"
        )
        release.set()
        return await first, second

    first, second = asyncio.run(scenario())
    assert first.status_code == 200
    assert json.loads(second.body)["deduped"] is True
    assert len(calls) == 1


def _request(body):
    from starlette.requests import Request
    payload = json.dumps(body).encode()
    scope = {
        "type": "http", "method": "POST", "path": "/", "headers": [
            (b"x-moss-user-id", b"user:alice"), (b"content-type", b"application/json")
        ], "server": ("testserver", 80), "scheme": "http", "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    return Request(scope, receive)


def test_ui_websocket_carries_id_and_ignores_key_repeat():
    html = (Path(__file__).resolve().parents[1] / "moss" / "static" / "index.html").read_text()
    assert "message: msg, clientMessageId" in html
    assert "isComposing.value || e.isComposing || e.repeat" in html
