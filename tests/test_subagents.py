"""Read-only subagent view of Claude Code sessions."""

import asyncio
import json
import os

from starlette.requests import Request

import moss.session_status as st
import moss.subagents as sa
from moss.api import agent as agent_api


def _write(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _parent(tmp_path, sid="sid-parent"):
    project = tmp_path / "projects" / "-repo"
    project.mkdir(parents=True)
    parent = project / f"{sid}.jsonl"
    _write(parent, [])
    (project / sid / "subagents").mkdir(parents=True)
    return parent


def _agent(parent, agent_id, records, meta=None):
    d = parent.with_suffix("") / "subagents"
    _write(d / f"agent-{agent_id}.jsonl", records)
    if meta is not None:
        (d / f"agent-{agent_id}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return d / f"agent-{agent_id}.jsonl"


def _notify(agent_id, status, ts):
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": ts,
            "content": f"<task-notification>\n<task-id>{agent_id}</task-id>\n<status>{status}</status>\n"
                       f"<summary>done</summary>\n</task-notification>"}


def _prompt(text="do the thing", ts="2026-10-19T10:00:00Z"):
    return {"type": "user", "isSidechain": True, "timestamp": ts, "message": {"role": "user", "content": text}}


def _reply(text, ts, used=1000, model="claude-opus-5-5"):
    return {"type": "assistant", "isSidechain": True, "timestamp": ts, "effort": "high",
            "message": {"model": model, "content": [{"type": "text", "text": text}],
                        "usage": {"input_tokens": used, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}


def setup_function(_fn):
    st._scans.clear()


def test_lists_meta_status_and_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "_claude_settings", lambda d: ({}, ""))
    parent = _parent(tmp_path)
    _write(parent, [
        {"type": "system", "subtype": "local_command", "content": "<local-command-stdout>Set model to `Opus 5.5[1m]`</local-command-stdout>"},
        {"type": "assistant", "timestamp": "t", "message": {"model": "claude-opus-5-5", "content": [], "usage": {"input_tokens": 5}}},
        _notify("aaa", "completed", "2026-10-19T11:00:00Z"),
    ])
    path = _agent(parent, "aaa", [_prompt(), _reply("report", "2026-10-19T10:30:00Z", used=230000)],
                  {"agentType": "general-purpose", "description": "wt-skills", "toolUseId": "toolu_1", "spawnDepth": 1})
    os.utime(path, (1, 1))

    rows = sa.list_subagents(str(parent))

    assert len(rows) == 1
    row = rows[0]
    assert {k: row[k] for k in ("agentId", "description", "agentType", "spawnDepth", "toolUseId", "status", "startedAt")} == {
        "agentId": "aaa", "description": "wt-skills", "agentType": "general-purpose", "spawnDepth": 1,
        "toolUseId": "toolu_1", "status": "completed", "startedAt": "2026-10-19T10:00:00Z"}
    # Same API model as the parent, so the parent's [1m] window applies.
    assert (row["statusLine"]["contextWindow"], row["statusLine"]["contextPercent"]) == (1_000_000, 23)


def test_last_notification_wins_for_a_resumed_agent(tmp_path):
    parent = _parent(tmp_path)
    _write(parent, [_notify("aaa", "completed", "t1"), _notify("aaa", "failed", "t2")])
    _agent(parent, "aaa", [_prompt()])

    assert sa.list_subagents(str(parent))[0]["status"] == "failed"


def test_running_versus_stopped_without_notification(tmp_path):
    parent = _parent(tmp_path)
    fresh = _agent(parent, "new", [_prompt()])
    stale = _agent(parent, "old", [_prompt()])
    os.utime(fresh, (1000, 1000))
    os.utime(stale, (1000 - sa.RUNNING_WINDOW_SECONDS - 5, 1000 - sa.RUNNING_WINDOW_SECONDS - 5))

    rows = {r["agentId"]: r["status"] for r in sa.list_subagents(str(parent), now=1000 + 1)}

    assert rows == {"new": "running", "old": "stopped"}


def test_missing_meta_falls_back_to_agent_id(tmp_path):
    parent = _parent(tmp_path)
    _agent(parent, "nometa", [_prompt()])

    row = sa.list_subagents(str(parent))[0]

    assert (row["description"], row["agentType"], row["spawnDepth"]) == ("nometa", "", 1)


def test_follows_continuation_symlink_inside_projects_root(tmp_path):
    old_parent = _parent(tmp_path, "sid-old")
    target = _agent(old_parent, "linked", [_prompt("from old dir")])
    new_parent = old_parent.parent / "sid-new.jsonl"
    _write(new_parent, [])
    (old_parent.parent / "sid-new" / "subagents").mkdir(parents=True)
    os.symlink(target, old_parent.parent / "sid-new" / "subagents" / "agent-linked.jsonl")

    assert [r["agentId"] for r in sa.list_subagents(str(new_parent))] == ["linked"]
    assert sa.subagent_history(str(new_parent), "linked")["messages"][0]["content"] == "from old dir"


def test_rejects_symlink_outside_projects_root_and_bad_ids(tmp_path):
    parent = _parent(tmp_path)
    outside = tmp_path / "secret.jsonl"
    _write(outside, [_prompt("secret")])
    os.symlink(outside, parent.with_suffix("") / "subagents" / "agent-evil.jsonl")

    assert sa.list_subagents(str(parent)) == []
    assert sa.subagent_jsonl(str(parent), "evil") is None
    for bad in ("../x", "a/b", "", "x" * 65):
        assert sa.subagent_jsonl(str(parent), bad) is None


def test_no_subagents_dir_or_parent(tmp_path):
    parent = tmp_path / "projects" / "-repo" / "solo.jsonl"
    parent.parent.mkdir(parents=True)
    _write(parent, [])

    assert sa.list_subagents(str(parent)) == []
    assert sa.list_subagents(None) == []


def test_history_pages_from_the_end(tmp_path):
    parent = _parent(tmp_path)
    _agent(parent, "aaa", [_prompt("p")] + [_reply(f"r{i}", f"t{i}") for i in range(5)])

    page = sa.subagent_history(str(parent), "aaa", limit=2, offset=0)
    earlier = sa.subagent_history(str(parent), "aaa", limit=2, offset=2)

    assert [m["parts"][0]["text"] for m in page["messages"]] == ["r3", "r4"]
    assert page["hasMore"] is True and page["total"] == 6
    assert [m["parts"][0]["text"] for m in earlier["messages"]] == ["r1", "r2"]
    assert sa.subagent_history(str(parent), "missing") is None


# ------------------------------------------------------------------ endpoints

def _request():
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "server": ("testserver", 80),
             "scheme": "http", "query_string": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def _wire(monkeypatch, parent, readable=True, harness="claude"):
    meta = {"sessionId": "sid-parent", "harness": harness, "cwd": "/repo", "alive": False}
    monkeypatch.setattr(agent_api, "get_cached_agent_session", lambda sid, h=None: meta if sid == "sid-parent" else None)
    monkeypatch.setattr(agent_api, "can_read_session", lambda m, u: readable)
    import moss.session_manager as sm
    monkeypatch.setattr(sm, "get_jsonl_path", lambda sid, cwd: str(parent))


def _body(response):
    return response.status_code, json.loads(response.body)


def test_endpoints_list_and_read(tmp_path, monkeypatch):
    parent = _parent(tmp_path)
    _agent(parent, "aaa", [_prompt("hello")], {"description": "d"})
    _wire(monkeypatch, parent)

    code, listed = _body(asyncio.run(agent_api.list_session_subagents("sid-parent", _request(), "claude")))
    assert code == 200 and [r["agentId"] for r in listed["subagents"]] == ["aaa"]

    code, hist = _body(asyncio.run(agent_api.subagent_history("sid-parent", "aaa", _request(), 200, 0, "claude")))
    assert code == 200 and hist["messages"][0]["content"] == "hello"

    code, _ = _body(asyncio.run(agent_api.subagent_history("sid-parent", "nope", _request(), 200, 0, "claude")))
    assert code == 404


def test_endpoints_require_read_access(tmp_path, monkeypatch):
    parent = _parent(tmp_path)
    _agent(parent, "aaa", [_prompt()])
    _wire(monkeypatch, parent, readable=False)

    assert asyncio.run(agent_api.list_session_subagents("sid-parent", _request(), "claude")).status_code == 403
    assert asyncio.run(agent_api.subagent_history("sid-parent", "aaa", _request(), 200, 0, "claude")).status_code == 403


def test_endpoints_unknown_session_and_other_harness(tmp_path, monkeypatch):
    parent = _parent(tmp_path)
    _wire(monkeypatch, parent, harness="codex")

    assert asyncio.run(agent_api.list_session_subagents("unknown", _request(), "claude")).status_code == 503
    code, listed = _body(asyncio.run(agent_api.list_session_subagents("sid-parent", _request(), "codex")))
    assert code == 200 and listed["subagents"] == []
