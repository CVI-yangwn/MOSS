import json

import pytest

from moss.services import agent_sessions, session_alias

A = "11111111-1111-4111-8111-111111111111"
B = "22222222-2222-4222-8222-222222222222"
C = "33333333-3333-4333-8333-333333333333"


def _write(root, sid, *records):
    d = root / "-proj"
    d.mkdir(exist_ok=True)
    (d / f"{sid}.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n")


def _msg(sid="x"):
    return {"type": "user", "message": {"role": "user", "content": "hi"}, "sessionId": sid}


def _cont(old, new):
    return {"type": "continued-in", "sessionId": old, "continuedInSessionId": new}


@pytest.fixture(autouse=True)
def projects(tmp_path, monkeypatch):
    monkeypatch.setattr(session_alias, "get_projects_dirs", lambda: [str(tmp_path)])
    session_alias.clear_cache()
    yield tmp_path
    session_alias.clear_cache()


def test_follows_a_chain_to_the_live_transcript(projects):
    _write(projects, A, _msg(), _cont(A, B))
    _write(projects, B, _msg(), _cont(B, C))
    _write(projects, C, _msg())
    assert session_alias.resolve_continuation(A) == C
    assert session_alias.resolve_continuation(B) == C
    assert session_alias.resolve_continuation(C) is None


def test_a_resumed_session_is_not_aliased(projects):
    # A user/assistant record after the marker means the old session is live again.
    _write(projects, A, _cont(A, B), _msg())
    _write(projects, B, _msg())
    assert session_alias.resolve_continuation(A) is None


def test_missing_successor_or_loop_resolves_to_nothing(projects):
    _write(projects, A, _msg(), _cont(A, B))  # B's transcript does not exist yet
    assert session_alias.resolve_continuation(A) is None
    session_alias.clear_cache()
    _write(projects, B, _msg(), _cont(B, A))
    assert session_alias.resolve_continuation(A) in (None, B)


def test_rejects_non_uuid_ids(projects):
    assert session_alias.resolve_continuation("../../etc/passwd") is None
    assert session_alias.resolve_continuation("tmux:society") is None


def test_cached_lookup_returns_the_successor_for_an_old_id(projects, monkeypatch):
    _write(projects, A, _msg(), _cont(A, B))
    _write(projects, B, _msg())
    live = {"sessionId": B, "harness": "claude", "alive": True}
    monkeypatch.setattr(agent_sessions, "_SESSION_ID_CACHE", {("claude", B): live})
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})
    meta = agent_sessions.get_cached_agent_session(A, "claude")
    assert meta["sessionId"] == B and meta["continuedFrom"] == A
    assert agent_sessions.get_cached_agent_session(B, "claude")["sessionId"] == B
