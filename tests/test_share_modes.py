import asyncio
import json
import threading

import pytest
from starlette.requests import Request

from moss import ownership, session_manager
from moss.api import agent as api
from moss.auth import CurrentUser
from moss.services import agent_sessions as service


def request(body):
    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode()}
    return Request({"type": "http", "headers": [], "method": "POST", "path": "/"}, receive)


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    actor = CurrentUser("user:actor", "actor", True)
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(api, "current_user", lambda _: actor)
    monkeypatch.setattr(api, "_FORK_DEDUPE", {})
    monkeypatch.setattr(api, "_FORK_INFLIGHT", {})
    monkeypatch.setattr(service, "_SESSION_ID_CACHE", {})
    monkeypatch.setattr(service, "clear_agent_session_cache", lambda: None)
    source = {"sessionId": "source", "harness": "claude", "ownerUserId": actor.user_id,
              "cwd": "/work", "tmuxSession": "source-pane"}
    monkeypatch.setattr(service, "get_agent_session", lambda *_: source)
    monkeypatch.setattr(service, "can_read_session", lambda *_: True)
    monkeypatch.setattr(service, "can_manage_session", lambda *_: True)
    return actor, source


def test_session_default_and_mode_validation(isolated, monkeypatch):
    actor, _ = isolated
    monkeypatch.setattr(service, "fork_agent_session", lambda *_: pytest.fail("must not fork"))
    result = service.share_agent_session("source", actor, "bob", "write")
    assert result["mode"] == "session" and result["sessionId"] == "source"
    assert result["childSessionId"] is None
    assert result["grant"]["permission"] == "write"
    invalid = service.share_agent_session("source", actor, "bob", "read", mode="invalid")
    assert not invalid["success"]


def test_fork_share_owner_before_creation(isolated, monkeypatch):
    actor, _ = isolated
    monkeypatch.setattr(service, "can_manage_session", lambda *_: False)
    monkeypatch.setattr(service, "fork_agent_session", lambda *_: pytest.fail("unauthorized fork"))
    assert service.share_agent_session("source", actor, "bob", "read", mode="fork")["error"] == "Forbidden"


@pytest.mark.parametrize("permission", ["read", "write"])
def test_fork_share_only_grants_child_owned_by_actor(isolated, monkeypatch, permission):
    actor, _ = isolated
    calls = []
    def fork(user, sid, harness):
        calls.append((user, sid, harness))
        ownership.set_session_owner("child", user)
        return {"success": True, "sessionId": "child", "name": "child-pane", "harness": "claude"}
    monkeypatch.setattr(service, "fork_agent_session", fork)
    result = service.share_agent_session("source", actor, "bob", permission, "claude", mode="fork")
    assert result["success"] and result["sourceSessionId"] == "source"
    assert result["childSessionId"] == result["sessionId"] == "child"
    assert result["filesIsolated"] is False
    assert calls == [(actor, "source", "claude")]
    assert ownership.get_session_owner("child")["user_id"] == actor.user_id
    assert not ownership.list_session_shares("claude:source")
    assert ownership.list_session_shares("claude:child")[0]["permission"] == permission


def test_grant_partial_failure_rolls_back_child_not_concurrent_state(isolated, monkeypatch):
    actor, _ = isolated
    ownership.set_session_owner("source", actor)
    def fork(*_):
        ownership.set_session_owner("child", actor)
        ownership.set_tmux_owner("child-pane", actor)
        ownership.set_session_owner("unrelated", actor)
        service._SESSION_ID_CACHE[("claude", "child")] = {"sessionId": "child"}
        return {"success": True, "sessionId": "child", "harness": "claude", "name": "child-pane"}
    def grant(*args):
        ownership.grant_session_share(*args)
        raise RuntimeError("disk error after grant")
    killed = []
    monkeypatch.setattr(service, "fork_agent_session", fork)
    monkeypatch.setattr(service, "grant_session_share", grant)
    monkeypatch.setattr(session_manager, "kill_tmux_session", lambda name: killed.append(name) or {"success": True})
    result = service.share_agent_session("source", actor, "bob", "read", mode="fork")
    assert not result["success"] and result["cleanedUp"]
    assert result["childSessionId"] == "child" and "disk error" in result["error"]
    assert killed == ["child-pane"]
    assert ownership.get_session_owner("child") is None
    assert ownership.get_tmux_owner("child-pane") is None
    assert not ownership.list_session_shares("claude:child")
    assert ownership.get_session_owner("source") and ownership.get_session_owner("unrelated")
    assert ("claude", "child") not in service._SESSION_ID_CACHE


def test_cleanup_failure_is_reported(isolated, monkeypatch):
    actor, _ = isolated
    monkeypatch.setattr(service, "fork_agent_session", lambda *_: {
        "success": True, "sessionId": "child", "harness": "claude", "name": "child-pane"})
    monkeypatch.setattr(service, "grant_session_share", lambda *_: (_ for _ in ()).throw(ValueError("grant failed")))
    monkeypatch.setattr(session_manager, "kill_tmux_session", lambda _: {"success": False, "error": "kill failed"})
    result = service.share_agent_session("source", actor, "bob", "read", mode="fork")
    assert result["cleanedUp"] is False and result["cleanupErrors"] == ["kill failed"]


def test_fork_failure_does_not_grant(isolated, monkeypatch):
    actor, _ = isolated
    monkeypatch.setattr(service, "fork_agent_session", lambda *_: {"success": False, "error": "startup failed"})
    monkeypatch.setattr(service, "grant_session_share", lambda *_: pytest.fail("grant must not run"))
    result = service.share_agent_session("source", actor, "bob", "read", mode="fork")
    assert result["error"] == "startup failed" and result["childSessionId"] is None


@pytest.mark.parametrize("endpoint", ["fork", "share"])
def test_api_concurrent_request_id_singleflight(isolated, monkeypatch, endpoint):
    started, release = threading.Event(), threading.Event()
    calls = []
    def operation(*args, **kwargs):
        calls.append((args, kwargs))
        started.set()
        assert release.wait(5)
        return {"success": True, "sessionId": "child", "childSessionId": "child"}
    monkeypatch.setattr(api, "fork_agent_session" if endpoint == "fork" else "share_agent_session", operation)
    route = api.fork_session if endpoint == "fork" else api.add_share
    body = {"requestId": "retry", "mode": "fork", "username": "bob", "permission": "write"}
    async def run():
        first = asyncio.create_task(route("source", request(body), harness="claude"))
        assert await asyncio.to_thread(started.wait, 5)
        second = asyncio.create_task(route("source", request(body), harness="claude"))
        await asyncio.sleep(.03)
        release.set()
        one, two = await asyncio.gather(first, second)
        three = await route("source", request(body), harness="claude")
        await asyncio.sleep(0)
        assert not api._FORK_INFLIGHT
        return [json.loads(r.body) for r in (one, two, three)]
    results = asyncio.run(run())
    assert len(calls) == 1
    assert all(r["sessionId"] == "child" and r["requestId"] == "retry" for r in results)
    assert results[1]["deduped"] and results[2]["deduped"]
    if endpoint == "share":
        assert calls[0][1] == {"mode": "fork"}


def test_singleflight_cancellation_exception_and_retry(isolated):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        count = 0
        async def operation():
            nonlocal count
            count += 1
            started.set()
            await release.wait()
            raise RuntimeError("boom")
        first = asyncio.create_task(api._fork_singleflight("key", operation))
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.create_task(api._fork_singleflight("key", operation))
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(RuntimeError, match="boom"):
            await second
        await asyncio.sleep(0)
        assert count == 1 and not api._FORK_INFLIGHT and not api._FORK_DEDUPE
        async def retry():
            return {"success": True}
        assert (await api._fork_singleflight("key", retry))["success"]
    asyncio.run(run())


def test_singleflight_bounded_and_failed_result_not_cached(isolated, monkeypatch):
    monkeypatch.setattr(api, "_FORK_DEDUPE_MAX", 1)
    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        async def slow():
            started.set()
            await release.wait()
            return {"success": False, "error": "failed"}
        first = asyncio.create_task(api._fork_singleflight("one", slow))
        await started.wait()
        denied = await api._fork_singleflight("two", slow)
        assert not denied["success"] and "in flight" in denied["error"]
        release.set()
        assert not (await first)["success"]
        await asyncio.sleep(0)
        assert not api._FORK_INFLIGHT and not api._FORK_DEDUPE
    asyncio.run(run())


def test_share_api_invalid_mode_status(isolated):
    response = asyncio.run(api.add_share("source", request({"mode": "wrong"}), harness="claude"))
    assert response.status_code == 400
    assert "mode must" in json.loads(response.body)["error"]
