"""Tests for MOSS cross-harness orchestration (delegation & supervision loops)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from moss.services import agent_sessions, orchestrator
from moss.event_bus import event_bus


@pytest.fixture
def orch_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_ORCHESTRATOR_DB", str(tmp_path / "orch.sqlite3"))
    user = SimpleNamespace(user_id="user:alice", username="alice", is_admin=False)
    sessions = {
        "agy-1": {
            "sessionId": "agy-1",
            "harness": "agy",
            "cwd": str(tmp_path),
            "alive": True,
            "tmuxSession": "society_2:2",
            "tmuxPaneId": "%239",
            "ownerUserId": "user:alice",
        },
        "codex-1": {
            "sessionId": "codex-1",
            "harness": "codex",
            "cwd": str(tmp_path),
            "alive": True,
            "tmuxSession": "monitor:1",
            "tmuxPaneId": "%11",
            "ownerUserId": "user:alice",
        },
    }
    histories = {
        "agy-1": [
            {"role": "assistant", "content": "已实现新功能并补单测。"},
            {"role": "assistant", "content": "Created At: raw tool output", "isToolOutput": True},
        ],
        "codex-1": [
            {"role": "assistant", "content": "准备就绪。"},
        ],
    }
    sent: list[tuple[str, str, str]] = []
    published: list[dict] = []

    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, h=None: sessions.get(sid))
    monkeypatch.setattr(
        agent_sessions,
        "get_agent_history",
        lambda sid, limit=40, offset=0, h=None: {"success": True, "messages": list(histories.get(sid, []))},
    )
    monkeypatch.setattr(
        agent_sessions,
        "send_agent_message",
        lambda sid, text, h=None: sent.append((sid, h or "", text)) or {"success": True},
    )
    monkeypatch.setattr("moss.ownership.can_write_session", lambda meta, u: True)

    orig_publish = event_bus.publish

    async def capture_publish(ev, **kw):
        published.append(dict(ev))
        return await orig_publish(ev, **kw)

    monkeypatch.setattr(event_bus, "publish", capture_publish)
    return SimpleNamespace(
        user=user,
        sessions=sessions,
        histories=histories,
        sent=sent,
        published=published,
        tmp_path=tmp_path,
    )


def test_parse_review_verdict_variants():
    approve = orchestrator.parse_review_verdict(
        "代码清晰无问题。\n<MOSS_REVIEW_VERDICT>\nVERDICT: APPROVE\nBLOCKERS:\n- None\nWARNINGS:\n- 可补一行注释\n</MOSS_REVIEW_VERDICT>"
    )
    assert approve["verdict"] == "APPROVE"
    assert approve["blockers"] == []
    assert approve["warnings"] == ["可补一行注释"]

    reject = orchestrator.parse_review_verdict(
        "<MOSS_REVIEW_VERDICT>\nVERDICT: REQUEST_CHANGES\nBLOCKERS:\n- [a.py:12] 空指针风险\n- [b.py:40] 缺少单测\nWARNINGS:\n- None\n</MOSS_REVIEW_VERDICT>"
    )
    assert reject["verdict"] == "REQUEST_CHANGES"
    assert len(reject["blockers"]) == 2

    uncertain = orchestrator.parse_review_verdict("我觉得大方向不错，再看看吧。")
    assert uncertain["verdict"] == "UNCERTAIN"


def test_delegation_auto_report_back(orch_env, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "M a.py", "diff": "+print(1)", "diffHash": "h1", "hasChanges": True},
    )
    res = orchestrator.create_delegation(
        user=orch_env.user,
        parent_session_id="agy-1",
        parent_harness="agy",
        target_harness="codex",
        target_session_id="codex-1",
        task_prompt="审查 a.py 的边界条件",
        context_mode="git_diff",
        auto_report_back=True,
    )
    assert res["success"]
    assert orch_env.sent[0][0] == "codex-1"
    assert "+print(1)" in orch_env.sent[0][2]

    orch_env.histories["codex-1"].append({"role": "assistant", "content": "发现 a.py 第 10 行未处理 None。"})
    asyncio.run(orchestrator.handle_event({
        "type": "session.completed",
        "sessionId": "codex-1",
        "localSessionId": "codex-1",
        "harness": "codex",
        "tmuxSession": "monitor:1",
    }))
    # Result auto-reported back to parent agy-1
    assert len(orch_env.sent) == 2
    assert orch_env.sent[1][0] == "agy-1"
    assert "发现 a.py 第 10 行未处理 None" in orch_env.sent[1][2]
    assert any(e.get("type") == "orchestrator.delegation_completed" for e in orch_env.published)


def test_supervision_loop_auto_mode_challenges_and_approves(orch_env, monkeypatch):
    diff_state = {"hash": "diff-r1", "diff": "+bug()"}
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "M foo.py", "diff": diff_state["diff"], "diffHash": diff_state["hash"], "hasChanges": True},
    )
    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_harness="codex",
        reviewer_session_id="codex-1",
        mode="auto",
        max_rounds=3,
    )
    assert created["success"]
    loop_id = created["loop"]["id"]

    # Round 1: agy finishes -> dispatched to codex
    asyncio.run(orchestrator.handle_event({
        "type": "session.completed",
        "sessionId": "agy-1",
        "localSessionId": "agy-1",
        "harness": "agy",
        "tmuxPaneId": "%239",
    }))
    loop = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert loop["state"] == "reviewing" and loop["currentRound"] == 1
    assert orch_env.sent[-1][0] == "codex-1"

    # Codex challenges with REQUEST_CHANGES -> auto sent back to agy-1
    orch_env.histories["codex-1"].append({
        "role": "assistant",
        "content": "<MOSS_REVIEW_VERDICT>\nVERDICT: REQUEST_CHANGES\nBLOCKERS:\n- [foo.py:5] bug() 会抛异常\n</MOSS_REVIEW_VERDICT>",
    })
    asyncio.run(orchestrator.handle_event({
        "type": "session.completed",
        "sessionId": "codex-1",
        "localSessionId": "codex-1",
        "harness": "codex",
    }))
    loop = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert loop["state"] == "watching"
    assert orch_env.sent[-1][0] == "agy-1"
    assert "bug() 会抛异常" in orch_env.sent[-1][2]

    # Round 2: agy fixes (new diff hash) -> codex approves
    diff_state.update({"hash": "diff-r2", "diff": "+safe()"})
    asyncio.run(orchestrator.handle_event({
        "type": "session.completed",
        "sessionId": "agy-1",
        "localSessionId": "agy-1",
        "harness": "agy",
    }))
    orch_env.histories["codex-1"].append({
        "role": "assistant",
        "content": "<MOSS_REVIEW_VERDICT>\nVERDICT: APPROVE\nBLOCKERS:\n- None\n</MOSS_REVIEW_VERDICT>",
    })
    asyncio.run(orchestrator.handle_event({
        "type": "session.completed",
        "sessionId": "codex-1",
        "localSessionId": "codex-1",
        "harness": "codex",
    }))
    loop = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert loop["state"] == "approved" and loop["currentRound"] == 2
    assert any(e.get("type") == "orchestrator.review_approved" for e in orch_env.published)


def test_supervision_loop_confirm_mode_and_stalled_diff_guard(orch_env, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "M foo.py", "diff": "+same", "diffHash": "same-hash", "hasChanges": True},
    )
    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_harness="codex",
        reviewer_session_id="codex-1",
        mode="confirm",
        max_rounds=2,
    )
    loop_id = created["loop"]["id"]

    # Builder completes -> reviewer reviews -> REQUEST_CHANGES -> pauses in awaiting_human
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "sessionId": "agy-1", "harness": "agy"}))
    orch_env.histories["codex-1"].append({
        "role": "assistant",
        "content": "<MOSS_REVIEW_VERDICT>\nVERDICT: REQUEST_CHANGES\nBLOCKERS:\n- 缺少边界检查\n</MOSS_REVIEW_VERDICT>",
    })
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "sessionId": "codex-1", "harness": "codex"}))
    loop = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert loop["state"] == "awaiting_human"
    assert loop["pendingReview"]["blockers"] == ["缺少边界检查"]
    assert not any(sid == "agy-1" for sid, _, _ in orch_env.sent)
    assert any(e.get("type") == "orchestrator.review_attention" for e in orch_env.published)

    # Human clicks send_back with extra feedback
    res = orchestrator.loop_action(orch_env.user, loop_id, "send_back", feedback="请补单测")
    assert res["success"] and res["loop"]["state"] == "watching"
    assert orch_env.sent[-1][0] == "agy-1" and "请补单测" in orch_env.sent[-1][2]

    # Builder finishes again with identical diffHash -> stalled guardrail halts loop
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "sessionId": "agy-1", "harness": "agy"}))
    loop = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert loop["state"] == "awaiting_human"
    assert loop["pendingReview"]["verdict"] == "STALLED"

    # Mode switching works cleanly
    switched = orchestrator.loop_action(orch_env.user, loop_id, "set_mode", mode="auto")
    assert switched["success"] and switched["loop"]["mode"] == "auto"


def test_dual_anchor_upgrades_pending_agy_pane_id(orch_env, monkeypatch):
    orch_env.sessions["tmux:agy:%239"] = {
        "sessionId": "tmux:agy:%239",
        "harness": "agy",
        "cwd": str(orch_env.tmp_path),
        "alive": True,
        "tmuxSession": "society_2:2",
        "tmuxPaneId": "%239",
        "ownerUserId": "user:alice",
    }
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "M a.py", "diff": "+x", "diffHash": "hx", "hasChanges": True},
    )
    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="tmux:agy:%239",
        builder_harness="agy",
        reviewer_harness="codex",
        reviewer_session_id="codex-1",
    )
    loop_id = created["loop"]["id"]
    asyncio.run(orchestrator.handle_event({
        "type": "session.completed",
        "sessionId": "agy-1",
        "localSessionId": "agy-1",
        "harness": "agy",
        "tmuxSession": "society_2:2",
        "tmuxPaneId": "%239",
    }))
    loop = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert loop["builder"]["sessionId"] == "agy-1"
    assert loop["state"] == "reviewing"


def test_auto_create_reviewer_uses_real_create_agent_session_signature(orch_env, monkeypatch):
    calls = []

    def fake_create(user, name=None, work_dir="", resume_id=None, dangerous=False, agent_type="claude", **kw):
        calls.append((user.user_id, name, work_dir, resume_id, dangerous, agent_type))
        return {"success": True, "sessionId": "codex-new", "tmuxSession": "rev-codex:0", "tmuxPaneId": "%55"}

    monkeypatch.setattr(agent_sessions, "create_agent_session", fake_create)
    res = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_harness="codex",
        reviewer_session_id="",
        instructions="重点检查 Python 3.10 兼容性",
    )
    assert res["success"]
    assert len(calls) == 1 and calls[0][5] == "codex"
    assert res["loop"]["reviewer"]["sessionId"] == "codex-new"
    assert res["loop"]["instructions"] == "重点检查 Python 3.10 兼容性"


def test_custom_supervision_instructions_persisted_and_injected(orch_env, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "M a.py", "diff": "+x=1", "diffHash": "h-inst", "hasChanges": True},
    )
    res = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_harness="codex",
        reviewer_session_id="codex-1",
        instructions="严禁改动无关文件",
    )
    loop_id = res["loop"]["id"]
    upd = orchestrator.loop_action(orch_env.user, loop_id, "set_instructions", instructions="必须验证边界异常")
    assert upd["success"] and upd["loop"]["instructions"] == "必须验证边界异常"
    trig = orchestrator.trigger_loop_review(orch_env.user, loop_id, extra_instructions="顺便检查日志泄露")
    assert trig["success"]
    assert "必须验证边界异常" in orch_env.sent[-1][2]
    assert "顺便检查日志泄露" in orch_env.sent[-1][2]


def test_orchestrator_owner_isolation_and_alert_text(orch_env, monkeypatch):
    from moss.api import alerts as alerts_api

    res = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_harness="codex",
        reviewer_session_id="codex-1",
    )
    loop_id = res["loop"]["id"]
    other_user = SimpleNamespace(user_id="user:bob", username="bob", is_admin=False)
    assert orchestrator.get_supervision_loop(other_user, loop_id) is None
    assert orchestrator.list_supervision_loops(other_user) == []
    denied = orchestrator.loop_action(other_user, loop_id, "stop")
    assert not denied["success"]

    title_ok, body_ok = asyncio.run(alerts_api.alert_text({
        "type": "orchestrator.review_approved",
        "cwdShort": "society",
        "summary": "codex 审查通过（Round 1）",
    }))
    assert "审查通过" in title_ok and "Round 1" in body_ok

    title_warn, body_warn = asyncio.run(alerts_api.alert_text({
        "type": "orchestrator.review_attention",
        "cwdShort": "society",
        "summary": "codex 提出质疑：空指针风险",
    }))
    assert "提出质疑" in title_warn and "空指针风险" in body_warn


def test_harness_converter_extracts_agy_conversation(tmp_path):
    import json
    from moss.services import harness_converter

    sid = "11111111-1111-4111-8111-111111111111"
    transcript = tmp_path / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    rows = [
        {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\n实现缓存层\n</USER_REQUEST>"},
        {"step_index": 1, "type": "PLANNER_RESPONSE", "content": "已完成缓存层实现。", "tool_calls": [{"name": "read_file", "args": {}}, {"name": "edit_file", "args": {}}]},
        {"step_index": 2, "type": "GENERIC", "content": "Created At: raw parallel tool output"},
    ]
    transcript.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    conv = harness_converter.extract_conversation("agy", str(transcript))
    assert conv.source_harness == "agy" and conv.session_id == sid
    assert [(m.role, m.text) for m in conv.messages] == [
        ("user", "实现缓存层"),
        ("assistant", "已完成缓存层实现。"),
    ]


def test_collab_rooms_roles_and_mention_resolution():
    from moss.collab_rooms import resolve_mention_targets

    members = [
        {"key": "local:agy:a1", "harness": "agy", "role": "builder", "title": "society"},
        {"key": "local:codex:c1", "harness": "codex", "role": "reviewer", "title": "rev"},
        {"key": "local:claude:cl1", "harness": "claude", "role": "architect", "title": "arch"},
    ]
    by_harness = resolve_mention_targets(members, "@codex 请看下 diff")
    assert [m["key"] for m in by_harness] == ["local:codex:c1"]

    by_role = resolve_mention_targets(members, "@architect @reviewer 一起评估下")
    assert {m["key"] for m in by_role} == {"local:claude:cl1", "local:codex:c1"}

    by_all = resolve_mention_targets(members, "@all 同步进度", exclude_key="local:agy:a1")
    assert {m["key"] for m in by_all} == {"local:codex:c1", "local:claude:cl1"}


def test_new_delegation_passes_initial_prompt_and_avoids_send_race(orch_env, monkeypatch):
    created_prompts = []

    def fake_create(user, name=None, work_dir="", resume_id=None, dangerous=False, agent_type="claude", prompt=None, **kw):
        created_prompts.append((agent_type, prompt))
        return {"success": True, "sessionId": "tmux:del-codex-1", "tmuxSession": "del-codex-1:0", "tmuxPaneId": "%88"}

    monkeypatch.setattr(agent_sessions, "create_agent_session", fake_create)
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "M x.py", "diff": "+x=2", "diffHash": "hx2", "hasChanges": True},
    )
    res = orchestrator.create_delegation(
        user=orch_env.user,
        parent_session_id="agy-1",
        parent_harness="agy",
        target_harness="codex",
        task_prompt="检查 x.py",
    )
    assert res["success"]
    assert len(created_prompts) == 1 and "检查 x.py" in created_prompts[0][1]
    assert orch_env.sent == []  # no duplicate send_agent_message race on fresh session


def test_dual_anchor_resolves_pending_reviewer_before_dispatch_and_delete(orch_env, monkeypatch):
    monkeypatch.setattr(
        agent_sessions,
        "create_agent_session",
        lambda user, **kw: {"success": True, "sessionId": "tmux:rev-codex-1", "tmuxSession": "rev-codex-1:0", "tmuxPaneId": "%77"},
    )
    monkeypatch.setattr(
        agent_sessions,
        "discover_agent_sessions_cached",
        lambda h=None: [{"sessionId": "codex-real-uuid", "harness": "codex", "alive": True, "tmuxPaneId": "%77", "tmuxSession": "rev-codex-1:0"}],
    )
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "M y.py", "diff": "+y=1", "diffHash": "hy1", "hasChanges": True},
    )
    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_harness="codex",
    )
    loop_id = created["loop"]["id"]
    trig = orchestrator.trigger_loop_review(orch_env.user, loop_id)
    assert trig["success"]
    assert orch_env.sent[-1][0] == "codex-real-uuid"
    assert trig["loop"]["reviewer"]["sessionId"] == "codex-real-uuid"

    deleted = orchestrator.loop_action(orch_env.user, loop_id, "delete")
    assert deleted["success"] and deleted["deleted"] is True
    assert orchestrator.get_supervision_loop(orch_env.user, loop_id) is None


def test_loop_action_reset_rounds_clears_round_and_diff_hash(orch_env, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "M z.py", "diff": "+z=1", "diffHash": "hz1", "hasChanges": True},
    )
    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
        max_rounds=1,
    )
    loop_id = created["loop"]["id"]
    trig = orchestrator.trigger_loop_review(orch_env.user, loop_id)
    assert trig["success"]
    assert trig["loop"]["currentRound"] == 1
    assert trig["loop"]["lastDiffHash"] == "hz1"

    reset = orchestrator.loop_action(orch_env.user, loop_id, "reset_rounds")
    assert reset["success"]
    assert reset["loop"]["currentRound"] == 0
    assert reset["loop"]["state"] == "watching"
    assert reset["loop"]["lastDiffHash"] == ""
    assert reset["loop"]["pendingReview"] is None


def test_coalesced_recheck_marks_round_stale_and_redispatches_latest_diff(orch_env, monkeypatch):
    current_git = {"status": "M a.py", "diff": "+v1", "diffHash": "h1", "hasChanges": True}
    monkeypatch.setattr(orchestrator, "collect_git_context", lambda cwd: dict(current_git))
    orch_env.histories["codex-1"].append({
        "role": "assistant",
        "content": "看起来没问题\n<MOSS_REVIEW_VERDICT>\nVERDICT: APPROVE\nBLOCKERS:\n- None\n</MOSS_REVIEW_VERDICT>",
    })

    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
        mode="auto",
        max_rounds=3,
    )
    loop_id = created["loop"]["id"]

    # Round 1 builder completes -> dispatches review for h1
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "reviewing"
    assert lp["currentRound"] == 1
    assert lp["lastDiffHash"] == "h1"
    assert lp["recheckPending"] is False
    sent_after_r1 = len(orch_env.sent)

    # While Round 1 is still reviewing, user edits twice in builder (h2 then h3)
    current_git.update({"diff": "+v2", "diffHash": "h2"})
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    current_git.update({"diff": "+v3", "diffHash": "h3"})
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "reviewing"
    assert lp["recheckPending"] is True
    assert len(orch_env.sent) == sent_after_r1  # did not interrupt active reviewer

    # Now Round 1 reviewer finishes with APPROVE (stale!) -> must mark STALE and re-dispatch h3
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "codex-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "reviewing"
    assert lp["recheckPending"] is False
    assert lp["currentRound"] == 2
    assert lp["lastDiffHash"] == "h3"
    assert lp["rounds"][0]["verdict"] == "STALE"
    assert lp["rounds"][0]["originalVerdict"] == "APPROVE"
    assert lp["rounds"][1]["verdict"] == "REVIEWING"
    assert len(orch_env.sent) == sent_after_r1 + 1
    assert "M a.py" in orch_env.sent[-1][2]
    assert "```diff" not in orch_env.sent[-1][2]


def test_recheck_pending_with_unchanged_diff_honors_verdict(orch_env, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "M b.py", "diff": "+same", "diffHash": "hsame", "hasChanges": True},
    )
    orch_env.histories["codex-1"].append({
        "role": "assistant",
        "content": "LGTM\n<MOSS_REVIEW_VERDICT>\nVERDICT: APPROVE\nBLOCKERS:\n- None\n</MOSS_REVIEW_VERDICT>",
    })

    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
    )
    loop_id = created["loop"]["id"]

    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    # Builder completes again without modifying git diff
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    assert orchestrator.get_supervision_loop(orch_env.user, loop_id)["recheckPending"] is True

    sent_before = len(orch_env.sent)
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "codex-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "approved"
    assert lp["recheckPending"] is False
    assert lp["rounds"][0]["verdict"] == "APPROVE"
    assert len(orch_env.sent) == sent_before  # no redundant review dispatched


def test_approved_loop_continues_watching_and_reviews_next_diff(orch_env, monkeypatch):
    current_git = {"status": "M c.py", "diff": "+task1", "diffHash": "ht1", "hasChanges": True}
    monkeypatch.setattr(orchestrator, "collect_git_context", lambda cwd: dict(current_git))
    orch_env.histories["codex-1"].append({
        "role": "assistant",
        "content": "任务1通过\n<MOSS_REVIEW_VERDICT>\nVERDICT: APPROVE\nBLOCKERS:\n- None\n</MOSS_REVIEW_VERDICT>",
    })

    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
        mode="auto",
        max_rounds=3,
    )
    loop_id = created["loop"]["id"]

    # Task 1 completes -> reviewed -> APPROVE
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "codex-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "approved"
    sent_after_task1 = len(orch_env.sent)

    # Same diff again while approved -> quietly skipped, stays approved (not STALLED)
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "approved"
    assert len(orch_env.sent) == sent_after_task1

    # Task 2 modifies code (new diffHash ht2) -> automatically wakes up and reviews!
    current_git.update({"diff": "+task2", "diffHash": "ht2"})
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "reviewing"
    assert lp["currentRound"] == 1
    assert lp["lastDiffHash"] == "ht2"
    assert len(orch_env.sent) == sent_after_task1 + 1
    assert "M c.py" in orch_env.sent[-1][2]
    assert "```diff" not in orch_env.sent[-1][2]


def test_set_cwd_action_and_head_commit_review(orch_env, monkeypatch, tmp_path):
    alt_repo = tmp_path / "worktree_alt"
    alt_repo.mkdir()
    current_git = {
        "status": "M a.py",
        "diff": "+dirty1",
        "diffHash": "h_dirty1",
        "hasChanges": True,
        "headSha": "aaa111",
        "commitStatus": "",
        "commitDiff": "",
    }
    monkeypatch.setattr(orchestrator, "collect_git_context", lambda cwd: dict(current_git))

    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
    )
    loop_id = created["loop"]["id"]

    # Invalid directory is rejected
    bad = orchestrator.loop_action(orch_env.user, loop_id, "set_cwd", cwd=str(tmp_path / "missing_dir"))
    assert not bad["success"]

    # Valid directory updates cwd and clears lastDiffHash
    ok = orchestrator.loop_action(orch_env.user, loop_id, "set_cwd", cwd=str(alt_repo))
    assert ok["success"]
    assert ok["loop"]["cwd"] == str(alt_repo)
    assert ok["loop"]["lastDiffHash"] == ""

    # Round 1 reviews dirty1 -> approved
    orch_env.histories["codex-1"].append({
        "role": "assistant",
        "content": "OK\n<MOSS_REVIEW_VERDICT>\nVERDICT: APPROVE\nBLOCKERS:\n- None\n</MOSS_REVIEW_VERDICT>",
    })
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "codex-1"}))
    assert orchestrator.get_supervision_loop(orch_env.user, loop_id)["state"] == "approved"

    # Builder commits changes -> working tree is clean, but HEAD moved to bbb222 with commitDiff!
    current_git.update({
        "status": "",
        "diff": "",
        "diffHash": "h_head_bbb222",
        "hasChanges": False,
        "headSha": "bbb222",
        "commitStatus": "bbb222 fix(moss): committed fix",
        "commitDiff": "diff --git a/a.py b/a.py\n+committed_fix",
    })
    sent_before = len(orch_env.sent)
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "reviewing"
    assert lp["lastDiffHash"] == "h_head_bbb222"
    assert len(orch_env.sent) == sent_before + 1
    assert str(alt_repo) in orch_env.sent[-1][2]
    assert "bbb222 fix(moss): committed fix" in orch_env.sent[-1][2]
    assert "```diff" not in orch_env.sent[-1][2]


def test_handoff_pipeline_auto_and_confirm_forward(orch_env, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "", "diff": "", "diffHash": "", "hasChanges": False, "headSha": "", "commitStatus": "", "commitDiff": ""},
    )

    # 1. Auto handoff: agy finishes -> automatically forwards instructions + summary to codex
    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
        edge_type="handoff",
        mode="auto",
        require_diff=False,
        instructions="根据上游设计实现接口并补单测",
    )
    assert created["success"]
    loop_id = created["loop"]["id"]
    assert created["loop"]["edgeType"] == "handoff"

    # Append a new upstream reply so builder_cursor advances
    orch_env.histories["agy-1"].append({"role": "assistant", "content": "方案已定：新增 /api/v2/items 接口"})
    sent_before = len(orch_env.sent)
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "watching"
    assert lp["currentRound"] == 1
    assert lp["rounds"][-1]["verdict"] == "HANDED_OFF"
    assert len(orch_env.sent) == sent_before + 1
    assert orch_env.sent[-1][0] == "codex-1"
    assert "根据上游设计实现接口并补单测" in orch_env.sent[-1][2]
    assert "新增 /api/v2/items 接口" in orch_env.sent[-1][2]

    # Same cursor again -> deduplicated, does not forward twice
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    assert len(orch_env.sent) == sent_before + 1

    # 2. Switch to confirm mode -> pauses in awaiting_human until user clicks forward
    orchestrator.loop_action(orch_env.user, loop_id, "set_mode", mode="confirm")
    orch_env.histories["agy-1"].append({"role": "assistant", "content": "第二阶段补充说明"})
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "awaiting_human"
    assert lp["pendingReview"]["verdict"] == "HANDOFF_READY"
    assert len(orch_env.sent) == sent_before + 1

    fwd = orchestrator.loop_action(orch_env.user, loop_id, "forward", feedback="优先跑回归测试")
    assert fwd["success"]
    assert fwd["loop"]["state"] == "watching"
    assert fwd["loop"]["currentRound"] == 2
    assert len(orch_env.sent) == sent_before + 2
    assert "优先跑回归测试" in orch_env.sent[-1][2]


def test_handoff_not_blocked_when_history_page_capped_at_40(orch_env, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "", "diff": "", "diffHash": "", "hasChanges": False, "headSha": "", "commitStatus": "", "commitDiff": ""},
    )
    # Simulate a long session where get_agent_history always returns a 40-message page without total
    orch_env.histories["agy-1"] = [{"role": "assistant", "content": f"old-{i}"} for i in range(40)]
    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
        edge_type="handoff",
        mode="auto",
        require_diff=False,
        instructions="继续下游任务",
    )
    loop_id = created["loop"]["id"]
    assert created["loop"]["lastBuilderCursor"] == 40

    # Replace the last message (still 40 messages in the page!) -> must still fire handoff!
    orch_env.histories["agy-1"] = orch_env.histories["agy-1"][1:] + [{"role": "assistant", "content": "第41条新产出"}]
    sent_before = len(orch_env.sent)
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    assert len(orch_env.sent) == sent_before + 1
    assert "第41条新产出" in orch_env.sent[-1][2]

    # Exact same reply again -> deduplicated
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    assert len(orch_env.sent) == sent_before + 1

    # Another new reply (still 40 messages!) -> fires round 2!
    orch_env.histories["agy-1"] = orch_env.histories["agy-1"][1:] + [{"role": "assistant", "content": "第42条新产出"}]
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    assert len(orch_env.sent) == sent_before + 2
    assert "第42条新产出" in orch_env.sent[-1][2]


def test_handoff_require_diff_forwards_committed_head_and_rereads_recheck_pending(orch_env, monkeypatch):
    current_git = {
        "status": "",
        "diff": "",
        "diffHash": "h_commit_999",
        "hasChanges": False,
        "headSha": "999aaa",
        "commitStatus": "999aaa feat: committed work",
        "commitDiff": "diff --git a/x.py b/x.py\n+ok",
    }
    monkeypatch.setattr(orchestrator, "collect_git_context", lambda cwd: dict(current_git))

    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
        edge_type="handoff",
        mode="auto",
        require_diff=True,
        instructions="接力验证已提交改动",
    )
    loop_id = created["loop"]["id"]
    orch_env.histories["agy-1"].append({"role": "assistant", "content": "已提交 999aaa"})
    sent_before = len(orch_env.sent)
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["currentRound"] == 1
    assert len(orch_env.sent) == sent_before + 1
    assert "999aaa feat: committed work" in orch_env.sent[-1][2]

    # Concurrent recheck_pending set during reviewer snapshot must prevent false APPROVE
    rev_loop = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
        edge_type="review",
        mode="auto",
    )["loop"]["id"]
    current_git.update({"status": "M x.py", "diff": "+v1", "diffHash": "hr1", "hasChanges": True})
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    assert orchestrator.get_supervision_loop(orch_env.user, rev_loop)["state"] == "reviewing"

    orig_snap = orchestrator._session_history_snapshot

    def racy_snapshot(sid, harness):
        if sid == "codex-1":
            # Simulate builder completing a new edit while reviewer history is being read
            current_git.update({"diff": "+v2", "diffHash": "hr2"})
            with orchestrator._DB_LOCK, orchestrator._connect() as conn:
                conn.execute("UPDATE supervision_loops SET recheck_pending = 1 WHERE id = ?", (rev_loop,))
            return 2, "<MOSS_REVIEW_VERDICT>\nVERDICT: APPROVE\nBLOCKERS:\n- None\n</MOSS_REVIEW_VERDICT>"
        return orig_snap(sid, harness)

    monkeypatch.setattr(orchestrator, "_session_history_snapshot", racy_snapshot)
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "codex-1"}))
    after = orchestrator.get_supervision_loop(orch_env.user, rev_loop)
    assert after["state"] == "reviewing"
    assert after["rounds"][0]["verdict"] == "STALE"
    assert after["lastDiffHash"] == "hr2"


def test_auto_handoff_pauses_at_max_rounds_with_clear_reason(orch_env, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "collect_git_context",
        lambda cwd: {"status": "", "diff": "", "diffHash": "", "hasChanges": False, "headSha": "", "commitStatus": "", "commitDiff": ""},
    )
    created = orchestrator.create_supervision_loop(
        user=orch_env.user,
        builder_session_id="agy-1",
        builder_harness="agy",
        reviewer_session_id="codex-1",
        reviewer_harness="codex",
        edge_type="handoff",
        mode="auto",
        max_rounds=2,
        require_diff=False,
        instructions="继续下游扩展",
    )
    loop_id = created["loop"]["id"]
    with orchestrator._DB_LOCK, orchestrator._connect() as conn:
        conn.execute(
            "UPDATE supervision_loops SET current_round = 2 WHERE id = ?",
            (loop_id,),
        )
    orch_env.histories["agy-1"].append({"role": "assistant", "content": "第3轮产出"})
    sent_before = len(orch_env.sent)
    asyncio.run(orchestrator.handle_event({"type": "session.completed", "localSessionId": "agy-1"}))
    lp = orchestrator.get_supervision_loop(orch_env.user, loop_id)
    assert lp["state"] == "awaiting_human"
    assert lp["currentRound"] == 2
    assert "2/2" in (lp["pendingReview"]["blockers"][0])
    assert len(orch_env.sent) == sent_before


def test_session_turn_snapshot_and_prompts_include_user_intent(orch_env, monkeypatch):
    # Empty history -> safe empty tuple
    orch_env.histories["empty-1"] = []
    assert orchestrator._session_turn_snapshot("empty-1", "agy") == (0, "", "")

    # Mixed user + non-string content + tool output + assistant
    long_req = "把连接做成可拖动积木，随时断开重接。" + ("细节" * 1500)
    orch_env.histories["agy-1"] = [
        None,
        {"role": "user", "content": 12345},
        {"role": "user", "content": [{"type": "text", "text": long_req}]},
        {"role": "assistant", "content": "raw tool dump", "isToolOutput": True},
        {"role": "assistant", "content": "已完成连接积木改造，支持动态两段绕线。"},
    ]
    total, u_prompt, a_reply = orchestrator._session_turn_snapshot("agy-1", "agy")
    assert total == 5
    assert u_prompt.startswith("把连接做成可拖动积木")
    assert a_reply == "已完成连接积木改造，支持动态两段绕线。"

    git_ctx = {"status": "M moss/static/index.html", "headSha": "abc123", "commitStatus": ""}
    rev_p = orchestrator.build_review_prompt(
        loop_name="agy → codex",
        round_num=1,
        max_rounds=3,
        builder_harness="agy",
        builder_reply=a_reply,
        git_ctx=git_ctx,
        instructions="核验需求完整性",
        cwd="/tmp/repo",
        user_prompt=u_prompt,
    )
    assert "## 用户对上游的原始需求输入" in rev_p
    assert "把连接做成可拖动积木" in rev_p
    assert len(rev_p) < 6000  # user_prompt truncated to <= 2000 chars

    ho_p = orchestrator.build_handoff_prompt(
        loop_name="agy ⚡→ claude",
        round_num=1,
        upstream_harness="agy",
        upstream_reply=a_reply,
        git_ctx=git_ctx,
        instructions="继续扩展边界场景",
        cwd="/tmp/repo",
        user_prompt=u_prompt,
    )
    assert "## 用户对上游的原始需求输入" in ho_p
    assert "把连接做成可拖动积木" in ho_p
    assert "已完成连接积木改造" in ho_p

    # Latest user message appears AFTER the last visible assistant message (e.g. only tool output followed)
    # plus malformed total metadata must not raise.
    monkeypatch.setattr(
        agent_sessions,
        "get_agent_history",
        lambda sid, limit=40, offset=0, h=None: {
            "success": True,
            "total": "not-an-int",
            "messages": [
                {"role": "user", "content": "旧需求"},
                {"role": "assistant", "content": "旧回复"},
                {"role": "user", "content": "最新需求：仅修改工具调用"},
                {"role": "assistant", "content": "tool stdout", "isToolOutput": True},
            ],
        },
    )
    total2, u2, a2 = orchestrator._session_turn_snapshot("agy-1", "agy")
    assert total2 == 4
    assert u2 == "最新需求：仅修改工具调用"
    assert a2 == "旧回复"
