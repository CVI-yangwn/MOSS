"""Share authorization and ownership transaction regression coverage (no live APIs)."""

import json
import multiprocessing
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from moss import ownership
from moss.auth import CurrentUser
from moss.services import agent_sessions


@pytest.fixture
def session_acl(monkeypatch, tmp_path):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(ownership, "_resolve_agent_tmux_name", lambda *a, **kw: "")
    owner = CurrentUser("user:owner", "owner", True)
    meta = {"sessionId": "security-session", "harness": "claude"}
    ownership.set_session_owner(meta["sessionId"], owner)
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda *a, **kw: dict(meta))
    return meta, owner


@pytest.mark.parametrize("permission", ["read", "write"])
def test_collaborators_cannot_manage_shares_or_promote_themselves(session_acl, permission):
    meta, owner = session_acl
    sid = meta["sessionId"]
    collaborator = CurrentUser("user:collaborator", "collaborator", True)
    assert agent_sessions.share_agent_session(sid, owner, collaborator.username, permission)["success"]
    assert ownership.can_read_session(meta, collaborator)
    assert ownership.can_write_session(meta, collaborator) == (permission == "write")
    before = ownership._load()
    attempts = [
        lambda: agent_sessions.share_agent_session(sid, collaborator, "third-party", "write"),
        # Both the add/upsert and update routes must reject read -> write self-promotion.
        lambda: agent_sessions.share_agent_session(sid, collaborator, collaborator.username, "write"),
        lambda: agent_sessions.update_agent_session_share(sid, collaborator, collaborator.user_id, "write"),
        lambda: agent_sessions.unshare_agent_session(sid, collaborator, collaborator.user_id),
        lambda: agent_sessions.create_agent_session_share_link(sid, collaborator, permission="write"),
        lambda: agent_sessions.create_agent_session_share_link(sid, collaborator, frozen=True),
    ]
    for attempt in attempts:
        assert attempt() == {"success": False, "error": "Forbidden"}
        assert ownership._load() == before
    # Share listing remains available to readers; only management is restricted.
    assert agent_sessions.list_agent_session_shares(sid, collaborator)["success"]


@pytest.mark.parametrize("admin", [False, True])
def test_owner_and_admin_can_manage_shares(session_acl, monkeypatch, admin):
    meta, owner = session_acl
    actor = CurrentUser("user:administrator", "administrator", True, "admin") if admin else owner
    sid = meta["sessionId"]
    assert agent_sessions.share_agent_session(sid, actor, "reader", "read")["success"]
    updated = agent_sessions.update_agent_session_share(sid, actor, "user:reader", "write")
    assert updated["grant"]["permission"] == "write"
    missing = agent_sessions.update_agent_session_share(sid, actor, "missing", "write")
    assert missing == {"success": False, "error": "Share not found"}
    monkeypatch.setattr(agent_sessions, "get_agent_history", lambda *a: {"success": True, "messages": [{}, {}]})
    link = agent_sessions.create_agent_session_share_link(sid, actor, frozen=True)
    assert link["success"] and link["link"]["frozenMessageCount"] == 2
    assert agent_sessions.unshare_agent_session(sid, actor, "reader")["removed"]
    assert not agent_sessions.unshare_agent_session(sid, actor, "reader")["removed"]


@pytest.mark.parametrize("global_id", [None, "node:claude:security-session"])
@pytest.mark.parametrize("canonical", [False, True])
def test_revoke_removes_legacy_fallback_grants(session_acl, global_id, canonical):
    meta, owner = session_acl
    if global_id:
        meta["globalSessionId"] = global_id
    reader = CurrentUser("user:reader", "reader", True)
    key = ownership.session_share_key(meta)
    ownership.grant_session_share(meta["sessionId"], "reader", "write", owner)
    ownership.grant_session_share(meta["sessionId"], "unrelated", "read", owner)
    if canonical:
        ownership.grant_session_share(key, "reader", "read", owner)
    assert ownership.can_read_session(meta, reader)
    result = agent_sessions.unshare_agent_session(meta["sessionId"], owner, "user:reader")
    assert result["success"] and result["removed"]
    assert not ownership.can_read_session(meta, reader)
    assert not ownership.can_write_session(meta, reader)
    for lookup_key in (key, meta["sessionId"]):
        assert "user:reader" not in ownership._load()["session_shares"].get(lookup_key, {}).get("grants", {})
    assert ownership.list_session_shares(meta["sessionId"])[0]["userId"] == "user:unrelated"


def test_mutation_errors_release_lock_and_nested_claims_do_not_deadlock(session_acl):
    meta, owner = session_acl
    with pytest.raises(ValueError):
        ownership.grant_session_share("s", "reader", "invalid", owner)
    ownership.set_tmux_owner("test-pane", owner)
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(ownership.claim_agent_session, meta, owner).result(timeout=5) == (True, "")
        assert pool.submit(ownership.claim_tmux, "test-pane", owner).result(timeout=5) == (True, "")
        assert pool.submit(ownership.bind_session_to_tmux_owner, "new-session", "test-pane").result(timeout=5)["user_id"] == owner.user_id


def test_thread_mutations_preserve_unrelated_state(session_acl, monkeypatch):
    _, owner = session_acl
    original_load = ownership._load

    def slow_load():
        state = original_load()
        time.sleep(0.003)  # Widen the stale-read window without a barrier inside the lock.
        return state

    monkeypatch.setattr(ownership, "_load", slow_load)

    def mutate(i):
        ownership.set_session_owner(f"thread-{i}", owner)
        ownership.grant_session_share("thread-shares", f"reader-{i}", "read", owner)
        ownership.create_session_group(owner, f"group-{i}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(mutate, range(16)))
    data = original_load()
    assert all(f"thread-{i}" in data["sessions"] for i in range(16))
    assert len(data["session_shares"]["thread-shares"]["grants"]) == 16
    assert len(data["session_groups"][owner.user_id]) == 16
    assert data["sessions"]["security-session"]["user_id"] == owner.user_id


def _process_mutations(state_file, index):
    ownership.STATE_FILE = state_file
    owner = CurrentUser("user:owner", "owner", True)
    for n in range(6):
        ownership.set_session_owner(f"process-{index}-{n}", owner)
        ownership.grant_session_share("process-shares", f"reader-{index}-{n}", "read", owner)


def test_process_mutations_preserve_all_writes(session_acl):
    ctx = multiprocessing.get_context("fork")
    processes = [ctx.Process(target=_process_mutations, args=(ownership.STATE_FILE, i)) for i in range(4)]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=15)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()
    with open(ownership.STATE_FILE) as file:
        data = json.load(file)
    assert all(f"process-{i}-{n}" in data["sessions"] for i in range(4) for n in range(6))
    assert len(data["session_shares"]["process-shares"]["grants"]) == 24


def test_binding_keeps_first_owner_under_concurrent_writers(session_acl):
    users = [CurrentUser(f"user:owner-{i}", f"owner-{i}", True) for i in range(12)]
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(lambda user: ownership.bind_session_owner("first-owner", ownership._owner(user)), users))
    assert len({record["user_id"] for record in results}) == 1
    assert ownership.get_session_owner("first-owner")["user_id"] == results[0]["user_id"]
