"""End-to-end tests for the Multi-Agent Merge Council (Mediator Box) workflow."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from moss.services import merge_council as mc
from moss.services import orchestrator as orch


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _setup_multi_worktree_repo(tmp_path: Path):
    base = tmp_path / "repo"
    base.mkdir()
    _git(base, "init", "-b", "main")
    _git(base, "config", "user.email", "test@example.com")
    _git(base, "config", "user.name", "Test")
    (base / "pipeline.py").write_text("def produce(x):\n    return x + 1\n", encoding="utf-8")
    _git(base, "add", "pipeline.py")
    _git(base, "commit", "-m", "initial")

    wt_a = tmp_path / "wt-a"
    wt_b = tmp_path / "wt-b"
    wt_med = tmp_path / "wt-med"
    _git(base, "worktree", "add", "-b", "feat-a", str(wt_a))
    _git(base, "worktree", "add", "-b", "feat-b", str(wt_b))
    _git(base, "worktree", "add", "-b", "merge-med", str(wt_med))

    # Worktree A: committed change
    (wt_a / "pipeline.py").write_text(
        "def produce(x, strict=True):\n    if strict and x < 0:\n        raise ValueError('neg')\n    return x + 2\n",
        encoding="utf-8",
    )
    _git(wt_a, "add", "pipeline.py")
    _git(wt_a, "commit", "-m", "feat-a: strict validation")

    # Worktree B: uncommitted dirty change (must work WITHOUT requiring clean git!)
    (wt_b / "pipeline.py").write_text(
        "def produce(x, retry=2):\n    return (x + 3) * max(1, retry)\n",
        encoding="utf-8",
    )
    advisor_dir = tmp_path / "advisor-notes"
    advisor_dir.mkdir()
    return base, wt_a, wt_b, wt_med, advisor_dir


def test_collect_council_git_context_handles_multi_worktrees_and_dirty_tree(tmp_path):
    _base, wt_a, wt_b, wt_med, advisor_dir = _setup_multi_worktree_repo(tmp_path)
    members = [
        {"memberId": "M1", "harness": "claude", "displayName": "wt-a", "cwd": str(wt_a)},
        {"memberId": "M2", "harness": "codex", "displayName": "wt-b", "cwd": str(wt_b)},
        {"memberId": "M3", "harness": "hermes", "displayName": "arch", "cwd": str(advisor_dir)},
    ]
    ctx = mc.collect_council_git_context(members, {"cwd": str(wt_med)})
    assert ctx["baseSha"]
    assert "pipeline.py" in ctx["overlapFiles"]
    assert set(ctx["overlapFiles"]["pipeline.py"]) == {"M1", "M2"}

    d1 = ctx["memberDiffs"]["M1"]
    d2 = ctx["memberDiffs"]["M2"]
    d3 = ctx["memberDiffs"]["M3"]
    assert d1["role"] == "author" and "strict=True" in d1["diff"]
    assert d2["role"] == "author" and d2["dirty"] is True and "retry=2" in d2["diff"]
    assert d3["role"] == "advisor" and d3["diff"] == ""

    # Worktree discovery lists main + feat-a + feat-b + merge-med automatically
    wts = mc.list_repo_worktrees(str(_base))
    branches = {w["branch"] for w in wts}
    assert {"main", "feat-a", "feat-b", "merge-med"}.issubset(branches)


def test_update_slot_worktree_rebinds_branch_and_advisor_excluded_from_git_diff(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_ORCHESTRATOR_DB", str(tmp_path / "orch_wt.sqlite3"))
    base, wt_a, wt_b, wt_med, _ = _setup_multi_worktree_repo(tmp_path)
    user = SimpleNamespace(user_id="user:alice", username="alice", is_admin=True)
    # Simulate sessions that all started in the main repo root (`main`), NOT in their real worktrees!
    sessions = {
        "med": {"sessionId": "med", "localSessionId": "med", "harness": "codex", "cwd": str(base), "title": "Med", "ownerUserId": "user:alice"},
        "a": {"sessionId": "a", "localSessionId": "a", "harness": "claude", "cwd": str(base), "title": "A", "ownerUserId": "user:alice"},
        "b": {"sessionId": "b", "localSessionId": "b", "harness": "hermes", "cwd": str(base), "title": "B", "ownerUserId": "user:alice"},
    }
    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", lambda sid, h=None: sessions.get(sid))
    monkeypatch.setattr("moss.ownership.can_read_session", lambda meta, u: True)

    cid = mc.create_merge_council(user, name="Rebind Test")["council"]["id"]
    mc.set_council_mediator(user, cid, "med", "codex")
    mc.add_council_member(user, cid, "a", "claude")
    added_b = mc.add_council_member(user, cid, "b", "hermes")
    # availableWorktrees automatically populated from main repo
    assert len(added_b["council"]["availableWorktrees"]) >= 4

    # Rebind each slot to its real worktree
    r_med = mc.update_council_mediator_cwd(user, cid, str(wt_med))
    assert r_med["success"] is True and r_med["council"]["mediator"]["gitBranch"] == "merge-med"
    r_m1 = mc.update_council_member(user, cid, "M1", cwd=str(wt_a))
    assert r_m1["success"] is True and r_m1["council"]["members"][0]["gitBranch"] == "feat-a"
    r_m2 = mc.update_council_member(user, cid, "M2", cwd=str(wt_b))
    assert r_m2["success"] is True and r_m2["council"]["members"][1]["gitBranch"] == "feat-b"

    # Switching M2 to advisor excludes its git diff even when cwd is a git worktree
    r_adv = mc.update_council_member(user, cid, "M2", role="advisor")
    assert r_adv["success"] is True
    ctx = mc.collect_council_git_context(r_adv["council"]["members"], r_adv["council"]["mediator"])
    assert ctx["memberDiffs"]["M2"]["role"] == "advisor"
    assert ctx["memberDiffs"]["M2"]["diff"] == ""


def test_merge_council_full_multi_round_debate_deadlock_and_phase3(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_ORCHESTRATOR_DB", str(tmp_path / "orch.sqlite3"))
    _base, wt_a, wt_b, wt_med, advisor_dir = _setup_multi_worktree_repo(tmp_path)
    user = SimpleNamespace(user_id="user:alice", username="alice", is_admin=True)

    sessions = {
        "med-1": {"sessionId": "med-1", "localSessionId": "med-1", "harness": "codex", "tmuxPaneId": "%10", "tmuxSession": "med:0", "cwd": str(wt_med), "title": "Mediator", "ownerUserId": "user:alice"},
        "mem-a": {"sessionId": "mem-a", "localSessionId": "mem-a", "harness": "claude", "tmuxPaneId": "%11", "tmuxSession": "wta:0", "cwd": str(wt_a), "title": "Agent A", "ownerUserId": "user:alice"},
        "mem-b": {"sessionId": "mem-b", "localSessionId": "mem-b", "harness": "agy", "tmuxPaneId": "%12", "tmuxSession": "wtb:0", "cwd": str(wt_b), "title": "Agent B", "ownerUserId": "user:alice"},
        "mem-c": {"sessionId": "mem-c", "localSessionId": "mem-c", "harness": "hermes", "tmuxPaneId": "%13", "tmuxSession": "adv:0", "cwd": str(advisor_dir), "title": "Advisor", "ownerUserId": "user:alice"},
    }
    sent_prompts: list[tuple[str, str, str]] = []
    history_state: dict[str, tuple[int, str]] = {sid: (1, "") for sid in sessions}

    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", lambda sid, h=None: sessions.get(sid))
    monkeypatch.setattr("moss.ownership.can_read_session", lambda meta, u: True)
    monkeypatch.setattr(mc, "_resolve_live_session_id", lambda sid, h, p="", t="": sid)
    monkeypatch.setattr(mc, "_session_history_snapshot", lambda sid, h: history_state.get(sid, (0, "")))

    def fake_send(sid, prompt, harness=None):
        sent_prompts.append((sid, harness or "", prompt))
        return {"success": True}

    monkeypatch.setattr("moss.services.agent_sessions.send_agent_message", fake_send)

    # 1. Create Merge Box and populate Mediator + 3 dynamic slots
    created = mc.create_merge_council(user, name="Feature Merge", deadlock_policy="human_tiebreak", max_rounds=3)
    assert created["success"] is True
    cid = created["council"]["id"]

    assert mc.set_council_mediator(user, cid, "med-1", "codex")["success"] is True
    assert mc.add_council_member(user, cid, "mem-a", "claude")["success"] is True
    assert mc.add_council_member(user, cid, "mem-b", "agy")["success"] is True
    assert mc.add_council_member(user, cid, "mem-c", "hermes")["success"] is True

    # 2. Start -> Phase 1 sent to Mediator (English, uses "Mediator", never "合并者C")
    started = mc.start_merge_council(user, cid)
    assert started["success"] is True
    assert started["council"]["state"] == "planning"
    assert sent_prompts[-1][0] == "med-1"
    p1 = sent_prompts[-1][2]
    assert "You are the Mediator" in p1
    assert "合并者C" not in p1
    assert "<MOSS_COUNCIL_PLAN>" in p1

    def complete(sid: str, reply: str):
        cur, _ = history_state[sid]
        history_state[sid] = (cur + 1, reply)
        asyncio.run(mc.handle_council_event({
            "type": "session.completed",
            "localSessionId": sid,
            "sessionId": sid,
            "harness": sessions[sid]["harness"],
            "tmuxPaneId": sessions[sid]["tmuxPaneId"],
        }))

    # 3. Mediator finishes Phase 1 with 2 coupled clusters (C2 depends on C1)
    complete("med-1", "Plan ready.\n<MOSS_COUNCIL_PLAN>" + json.dumps({
        "auto_mergeable": [],
        "clusters": [
            {
                "id": "C1",
                "title": "Signature & validation",
                "depends_on": [],
                "involved_members": ["M1", "M2"],
                "files": ["pipeline.py"],
                "why_coupled": "Signature and validation behavior are coupled",
                "divergences_summary": "M1 adds strict validation, M2 adds retry",
                "questions_by_member": {"M1": ["Why strict?"], "M2": ["Why retry?"]},
            },
            {
                "id": "C2",
                "title": "Return value contract",
                "depends_on": ["C1"],
                "involved_members": ["M1", "M2"],
                "files": ["pipeline.py"],
                "why_coupled": "Depends on C1 signature",
                "divergences_summary": "M1 returns x+2, M2 returns (x+3)*retry",
                "questions_by_member": {"M1": ["Why +2?"], "M2": ["Why +3?"]},
            },
        ],
    }) + "</MOSS_COUNCIL_PLAN>")

    c = mc.get_merge_council(user, cid)
    assert c["state"] == "debating_stances"
    assert c["activeClusterId"] == "C1"
    # Only M1 and M2 were queried (not uninvolved M3)
    assert set(c["pendingMembers"].keys()) == {"M1", "M2"}

    # Simulate M1 accidentally touching a file during read-only debate -> must log dirty warning!
    (wt_a / "accidental.tmp").write_text("oops", encoding="utf-8")

    # 4. Both members submit Round 1 stances -> Mediator synthesizes Proposal 1
    complete("mem-a", "<MOSS_MEMBER_STANCE>" + json.dumps({
        "cluster_id": "C1", "member_id": "M1",
        "invariants": ["Negative x must raise ValueError"],
        "pitfalls_avoided": ["Silent corrupt output on negative inputs"],
        "coupling_notes": ["C2 return formula depends on validated x"],
        "suggested_synthesis": "Keep strict validation before retry loop",
    }) + "</MOSS_MEMBER_STANCE>")
    complete("mem-b", "<MOSS_MEMBER_STANCE>" + json.dumps({
        "cluster_id": "C1", "member_id": "M2",
        "invariants": ["Transient failures must retry"],
        "pitfalls_avoided": ["Flaky pipeline step"],
        "coupling_notes": ["Retry must not swallow ValueError"],
        "suggested_synthesis": "Validate first, then retry",
    }) + "</MOSS_MEMBER_STANCE>")

    c = mc.get_merge_council(user, cid)
    assert c["state"] == "synthesizing"
    assert c["clusterState"]["C1"]["dirtyWarnings"], "Read-only mutation warning must be recorded"

    # 5. Mediator emits Round 1 Proposal -> cross-debate challenges sent to M1 & M2
    complete("med-1", "<MOSS_COUNCIL_PROPOSAL>" + json.dumps({
        "cluster_id": "C1", "round": 1, "status": "PROPOSE",
        "proposal_summary": "produce(x, strict=True, retry=1): validate first, then retry",
        "adopted_from": {"M1": ["strict validation"], "M2": ["retry parameter"]},
        "tradeoffs": ["Default retry=1 for backward compat"],
        "coupling_constraints": ["Validation precedes retry"],
        "peer_arguments_relay": {"M1": "M2 needs retry>=1", "M2": "M1 requires ValueError on x<0"},
        "targeted_questions": {"M1": "OK?", "M2": "OK?"},
    }) + "</MOSS_COUNCIL_PROPOSAL>")
    assert mc.get_merge_council(user, cid)["state"] == "challenging"

    # 6. Round 1 Cross-Debate: M1 OBJECTS with counterexample, M2 AGREES -> triggers Round 2!
    complete("mem-a", "<MOSS_MEMBER_CHALLENGE>" + json.dumps({
        "cluster_id": "C1", "member_id": "M1", "round": 1,
        "peer_response": "Agree retry is useful, but retry=0 must raise ValueError instead of clamping.",
        "verdict": "OBJECT",
        "counterexamples": [{"target": "max(1, retry)", "scenario": "retry=0 silently runs once", "impact": "Masks bad config"}],
    }) + "</MOSS_MEMBER_CHALLENGE>")
    complete("mem-b", "<MOSS_MEMBER_CHALLENGE>" + json.dumps({
        "cluster_id": "C1", "member_id": "M2", "round": 1,
        "peer_response": "Concede strict validation before retry.",
        "verdict": "AGREE",
    }) + "</MOSS_MEMBER_CHALLENGE>")

    c = mc.get_merge_council(user, cid)
    assert c["state"] == "synthesizing" and c["currentRound"] == 2

    # 7. Round 2 Mediator revises Proposal -> both M1 & M2 AGREE -> C1 auto-locks, C2 auto-starts!
    complete("med-1", "<MOSS_COUNCIL_PROPOSAL>" + json.dumps({
        "cluster_id": "C1", "round": 2, "status": "PROPOSE",
        "proposal_summary": "Validate x>=0 and retry>=1 (raise ValueError on retry<1)",
        "final_decision": "Signature produce(x, strict=True, retry=1); validate x>=0 and retry>=1 before executing",
        "coupling_constraints": ["retry is guaranteed >= 1"],
        "peer_arguments_relay": {"M1": "Updated retry check", "M2": "M1 flagged silent clamp on retry=0"},
        "targeted_questions": {"M1": "Fixed?", "M2": "Concede retry>=1 check?"},
    }) + "</MOSS_COUNCIL_PROPOSAL>")
    complete("mem-a", "<MOSS_MEMBER_CHALLENGE>" + json.dumps({"cluster_id": "C1", "member_id": "M1", "round": 2, "peer_response": "Concede", "verdict": "AGREE"}) + "</MOSS_MEMBER_CHALLENGE>")
    complete("mem-b", "<MOSS_MEMBER_CHALLENGE>" + json.dumps({"cluster_id": "C1", "member_id": "M2", "round": 2, "peer_response": "Concede", "verdict": "AGREE"}) + "</MOSS_MEMBER_CHALLENGE>")

    c = mc.get_merge_council(user, cid)
    assert len(c["ledger"]) == 1 and c["ledger"][0]["clusterId"] == "C1"
    assert c["state"] == "debating_stances" and c["activeClusterId"] == "C2"
    # Verify C1's locked decision was injected into C2's prompt!
    assert "Signature produce(x, strict=True, retry=1)" in sent_prompts[-1][2]

    # 8. C2 Round 1 stances -> Mediator declares DEADLOCK -> pauses in awaiting_human!
    complete("mem-a", "<MOSS_MEMBER_STANCE>" + json.dumps({"cluster_id": "C2", "member_id": "M1", "invariants": ["x+2"]}) + "</MOSS_MEMBER_STANCE>")
    complete("mem-b", "<MOSS_MEMBER_STANCE>" + json.dumps({"cluster_id": "C2", "member_id": "M2", "invariants": ["x+3"]}) + "</MOSS_MEMBER_STANCE>")
    complete("med-1", "<MOSS_COUNCIL_PROPOSAL>" + json.dumps({
        "cluster_id": "C2", "round": 1, "status": "DEADLOCK",
        "proposal_summary": "Irreducible formula difference (+2 vs +3)",
        "deadlock_options": [
            {"id": "opt1", "title": "Use +2", "favors": "M1", "pros": "Matches legacy", "cons": "Lower gain"},
            {"id": "opt2", "title": "Use +3", "favors": "M2", "pros": "Matches new spec", "cons": "Breaks legacy test"},
        ],
        "mediator_recommendation": "opt2 — aligns with updated spec",
    }) + "</MOSS_COUNCIL_PROPOSAL>")

    c = mc.get_merge_council(user, cid)
    assert c["state"] == "awaiting_human"
    assert c["deadlock"]["clusterId"] == "C2"
    assert len(c["deadlock"]["options"]) == 2

    # 9. Human resolves deadlock -> locks C2 and automatically dispatches Phase 3 (merging)!
    resolved = mc.resolve_council_deadlock(user, cid, option_id="opt2", custom_decision="Update legacy test too")
    assert resolved["success"] is True
    assert resolved["council"]["state"] == "merging"
    assert len(resolved["council"]["ledger"]) == 2
    assert resolved["council"]["ledger"][1]["decidedBy"] == "human_tiebreak"

    # 10. Mediator completes Phase 3 merge with a real host-verified log file -> enters Phase 3.5 author spot-check!
    ev_dir = Path(mc._council_evidence_dir(cid, create=True))
    log_file = ev_dir / "test1.log"
    log_file.write_text("tests/test_pipeline.py ............\n12 passed in 0.14s\n[MOSS_EXIT=0]\n", encoding="utf-8")

    complete("med-1", "<MOSS_MERGE_RESULT>" + json.dumps({
        "status": "COMPLETED",
        "summary": "Merged pipeline.py honoring C1 and C2; all tests passed",
        "files_changed": ["pipeline.py"],
        "tests_run": [{
            "command": "pytest tests/test_pipeline.py -q",
            "exit_code": 0,
            "log_path": str(log_file),
            "output_tail": "12 passed in 0.14s",
        }],
    }) + "</MOSS_MERGE_RESULT>")

    auditing = mc.get_merge_council(user, cid)
    assert auditing["state"] == "verifying_merge"
    # Only author members M1 & M2 are queried in Phase 3.5 (pure advisor M3 is excluded)
    assert set(auditing["pendingMembers"].keys()) == {"M1", "M2"}

    complete("mem-a", '<MOSS_MERGE_AUDIT>{"member_id": "M1", "verdict": "PASS", "breaches": []}</MOSS_MERGE_AUDIT>')
    complete("mem-b", '<MOSS_MERGE_AUDIT>{"member_id": "M2", "verdict": "PASS", "breaches": []}</MOSS_MERGE_AUDIT>')

    final = mc.get_merge_council(user, cid)
    assert final["state"] == "completed"
    assert final["mergeResult"]["verificationStatus"] == "verified"
    assert "12 passed in 0.14s" in final["mergeResult"]["tests_run"][0]["verified_tail"]
    assert "all tests passed" in final["mergeResult"]["summary"]


def test_merge_council_mediator_tiebreak_policy_and_rest_api(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_ORCHESTRATOR_DB", str(tmp_path / "orch_api.sqlite3"))
    from moss.app import app

    client = TestClient(app)
    resp = client.post("/api/orchestrator/councils", json={
        "name": "Auto Merge Box",
        "deadlockPolicy": "mediator_tiebreak",
        "maxRounds": 2,
        "instructions": "Prefer data safety",
    })
    assert resp.status_code == 200
    cid = resp.json()["council"]["id"]

    listed = client.get("/api/orchestrator/councils")
    assert listed.status_code == 200
    assert any(c["id"] == cid for c in listed.json()["councils"])

    patched = client.patch(f"/api/orchestrator/councils/{cid}", json={"maxRounds": 4})
    assert patched.status_code == 200
    assert patched.json()["council"]["maxRounds"] == 4

    deleted = client.delete(f"/api/orchestrator/councils/{cid}")
    assert deleted.status_code == 200


def test_frontend_merge_box_ui_and_js_syntax():
    html = Path("moss/static/index.html").read_text(encoding="utf-8")
    for marker in (
        "createOrchMergeCouncil",
        "orch-merge-frame",
        "orch-merge-mediator-slot",
        "orch-merge-members-grid",
        "onCouncilSlotDrop",
        "submitOrchCouncilResolve",
        "councilEmptySlotCount",
    ):
        assert marker in html, f"missing UI marker: {marker}"

    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)</script>", html)
    assert scripts
    for idx, src in enumerate(scripts):
        proc = subprocess.run(["node", "--check"], input=src, text=True, capture_output=True)
        assert proc.returncode == 0, f"script block {idx} syntax error: {proc.stderr}"


def test_extract_tagged_json_ignores_earlier_prose_tag_mention_and_braces():
    reply = (
        "Based on read-only inspection, I will summarize my stance in `<MOSS_MEMBER_STANCE>`.\n"
        "Note that dict keys like `{'notes': 1}` must not break parsing.\n\n"
        "<MOSS_MEMBER_STANCE>\n"
        '{"cluster_id": "C1", "member_id": "M1", "invariants": ["keep schema"], "suggested_synthesis": "layer validators"}\n'
        "</MOSS_MEMBER_STANCE>"
    )
    parsed = mc.extract_tagged_json(reply, "MOSS_MEMBER_STANCE")
    assert parsed is not None
    assert parsed["cluster_id"] == "C1"
    assert parsed["member_id"] == "M1"
    assert parsed["invariants"] == ["keep schema"]


def test_long_session_capped_at_40_advances_via_fingerprint_and_poll(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_ORCHESTRATOR_DB", str(tmp_path / "orch_cap40.sqlite3"))
    _, wt_a, wt_b, wt_med, _ = _setup_multi_worktree_repo(tmp_path)
    user = SimpleNamespace(user_id="user:alice", username="alice", is_admin=True)
    sessions = {
        "med-40": {"sessionId": "med-40", "localSessionId": "med-40", "harness": "hermes", "cwd": str(wt_med), "title": "Med", "ownerUserId": "user:alice"},
        "m1-40": {"sessionId": "m1-40", "localSessionId": "m1-40", "harness": "agy", "cwd": str(wt_a), "title": "M1", "ownerUserId": "user:alice"},
        "m2-40": {"sessionId": "m2-40", "localSessionId": "m2-40", "harness": "agy", "cwd": str(wt_b), "title": "M2", "ownerUserId": "user:alice"},
    }
    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", lambda sid, h=None: sessions.get(sid))
    monkeypatch.setattr("moss.ownership.can_read_session", lambda meta, u: True)
    monkeypatch.setattr(mc, "_resolve_live_session_id", lambda sid, h, p="", t="": sid)
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr("moss.services.agent_sessions.send_agent_message", lambda sid, msg, h=None: (sent.append((sid, msg)) or {"success": True}))

    # All 3 sessions are long-lived: history window is ALWAYS capped at total=40!
    history_state: dict[str, tuple[int, str]] = {
        "med-40": (40, "previous old reply from med"),
        "m1-40": (40, "previous old reply from m1"),
        "m2-40": (40, "previous old reply from m2"),
    }
    monkeypatch.setattr(mc, "_session_history_snapshot", lambda sid, h: history_state[sid])

    cid = mc.create_merge_council(user, name="Cap40")["council"]["id"]
    mc.set_council_mediator(user, cid, "med-40", "hermes")
    mc.add_council_member(user, cid, "m1-40", "agy")
    mc.add_council_member(user, cid, "m2-40", "agy")
    started = mc.start_merge_council(user, cid)
    assert started["success"] is True and started["council"]["state"] == "planning"

    # Mediator replies while total stays 40 -> poll_active_councils advances into debating_stances!
    history_state["med-40"] = (
        40,
        '<MOSS_COUNCIL_PLAN>{"auto_mergeable": [], "clusters": [{"id": "C1", "title": "Core", "files": ["pipeline.py"], "involved_members": ["M1", "M2"], "depends_on": []}]}</MOSS_COUNCIL_PLAN>',
    )
    asyncio.run(mc.poll_active_councils())
    c = mc.get_merge_council(user, cid)
    assert c is not None and c["state"] == "debating_stances"

    # M1 replies mid-turn WITHOUT closing tag -> periodic poll (require_tag=True) does NOT prematurely consume it!
    history_state["m1-40"] = (40, "Thinking about C1...")
    asyncio.run(mc.poll_active_councils())
    c = mc.get_merge_council(user, cid)
    assert c is not None and c["state"] == "debating_stances" and "M1" in c["pendingMembers"]

    # Both M1 (with prose `<MOSS_MEMBER_STANCE>` mention!) and M2 finish while total STAYS 40!
    history_state["m1-40"] = (
        40,
        'See `<MOSS_MEMBER_STANCE>` below (`{"x":1}`).\n<MOSS_MEMBER_STANCE>{"cluster_id": "C1", "member_id": "M1", "suggested_synthesis": "A"}</MOSS_MEMBER_STANCE>',
    )
    history_state["m2-40"] = (
        40,
        '<MOSS_MEMBER_STANCE>{"cluster_id": "C1", "member_id": "M2", "suggested_synthesis": "B"}</MOSS_MEMBER_STANCE>',
    )
    asyncio.run(mc.poll_active_councils())
    c = mc.get_merge_council(user, cid)
    assert c is not None and c["state"] == "synthesizing"
    assert set(c["clusterState"]["C1"]["stances"].keys()) == {"M1", "M2"}


def test_synthesis_prompt_no_truncation_dedupes_r2_and_cluster_scoped_diff(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_ORCHESTRATOR_DB", str(tmp_path / "orch_notrunc.sqlite3"))
    base, wt_a, wt_b, wt_med, _ = _setup_multi_worktree_repo(tmp_path)
    # Add a second unrelated file to wt_a so we can verify cluster-scoped diff filtering
    (wt_a / "aaa_unrelated.py").write_text("# unrelated big change\n" + ("x = 1\n" * 40), encoding="utf-8")
    ctx = mc.collect_council_git_context(
        [
            {"memberId": "M1", "role": "author", "harness": "agy", "displayName": "A", "cwd": str(wt_a)},
            {"memberId": "M2", "role": "author", "harness": "agy", "displayName": "B", "cwd": str(wt_b)},
        ],
        {"cwd": str(wt_med)},
    )
    council = {
        "id": "mc_notrunc",
        "maxRounds": 3,
        "context": ctx,
        "plan": {"clusters": [{"id": "C1", "title": "Core", "files": ["pipeline.py"], "involved_members": ["M1", "M2"], "depends_on": []}]},
        "clusterState": {},
        "ledger": [
            {
                "clusterId": "C0",
                "title": "Upstream",
                "decidedBy": "mediator_tiebreak",
                "decision": "Keep single schema",
                "couplingConstraints": ["No duplicate allowlists"],
                "tradeoffs": ["Dropped legacy static list"],
                "dissent": [{"note": "M2 preferred soft fallback"}],
            }
        ],
    }

    # 1. Round 1 Stance prompt gives direct peer worktree pointers + auto_mergeable visibility + dynamic peer ID (no inline diff dump)
    council["plan"]["auto_mergeable"] = [{"files": ["README.md"], "reason": "docs typo"}]
    r1_for_m2 = mc.build_round1_stance_prompt(council, council["plan"]["clusters"][0], "M2")
    assert str(wt_a) in r1_for_m2
    assert "feat-a" in r1_for_m2
    assert "README.md" in r1_for_m2
    assert '"member": "M1"' in r1_for_m2
    assert "aaa_unrelated.py" not in r1_for_m2
    assert "Dropped legacy static list" in r1_for_m2
    assert "M2 preferred soft fallback" in r1_for_m2

    # 2. Large stances (> 13,000 chars combined) preserve 100% of BOTH M1 and M2 fields in Round 1 Synthesis
    m1_stance = {"cluster_id": "C1", "member_id": "M1", "invariants": ["inv1 " + ("a" * 6000)], "suggested_synthesis": "M1_FINAL_SYNTH"}
    m2_stance = {"cluster_id": "C1", "member_id": "M2", "invariants": ["inv2 " + ("b" * 6000)], "suggested_synthesis": "M2_FINAL_SYNTH"}
    syn_r1 = mc.build_synthesis_prompt(council, council["plan"]["clusters"][0], 1, {"M1": m1_stance, "M2": m2_stance})
    assert "M1_FINAL_SYNTH" in syn_r1
    assert "M2_FINAL_SYNTH" in syn_r1

    # 3. Round 2 Synthesis avoids re-pasting full Round 1 stances and keeps full challenges
    challenges = {
        "M1": {"verdict": "AGREE_WITH_PATCH", "patch_or_condition": "M1_PATCH_DETAIL"},
        "M2": {"verdict": "OBJECT", "counterexamples": [{"scenario": "M2_COUNTEREXAMPLE_" + ("c" * 4500)}]},
    }
    syn_r2 = mc.build_synthesis_prompt(council, council["plan"]["clusters"][0], 2, {"M1": m1_stance, "M2": m2_stance}, latest_challenges=challenges)
    assert "already delivered in Round 1 above" in syn_r2
    assert "M1_FINAL_SYNTH" not in syn_r2
    assert "M1_PATCH_DETAIL" in syn_r2
    assert "M2_COUNTEREXAMPLE_" in syn_r2

    # 4. Extreme single-member payload spills to disk with explicit path instead of silent chop
    spill_text = mc._format_member_payload_map({"M1": {"huge": "z" * 500}}, council_id="mc_notrunc", label="C1_test", max_per_member=200)
    assert "READ FULL JSON AT:" in spill_text


def test_phase1_overlap_coverage_gate_and_round1_propose_enforcement(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_ORCHESTRATOR_DB", str(tmp_path / "orch_cov.sqlite3"))
    _, wt_a, wt_b, wt_med, _ = _setup_multi_worktree_repo(tmp_path)
    user = SimpleNamespace(user_id="user:alice", username="alice", is_admin=True)
    sessions = {
        "med": {"sessionId": "med", "localSessionId": "med", "harness": "codex", "cwd": str(wt_med), "title": "Med", "ownerUserId": "user:alice"},
        "m1": {"sessionId": "m1", "localSessionId": "m1", "harness": "claude", "cwd": str(wt_a), "title": "M1", "ownerUserId": "user:alice"},
        "m2": {"sessionId": "m2", "localSessionId": "m2", "harness": "agy", "cwd": str(wt_b), "title": "M2", "ownerUserId": "user:alice"},
    }
    sent: list[tuple[str, str]] = []
    history_state = {sid: (1, "") for sid in sessions}
    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", lambda sid, h=None: sessions.get(sid))
    monkeypatch.setattr("moss.ownership.can_read_session", lambda meta, u: True)
    monkeypatch.setattr(mc, "_resolve_live_session_id", lambda sid, h, p="", t="": sid)
    monkeypatch.setattr(mc, "_session_history_snapshot", lambda sid, h: history_state[sid])
    monkeypatch.setattr("moss.services.agent_sessions.send_agent_message", lambda sid, msg, h=None: (sent.append((sid, msg)) or {"success": True}))

    def complete(sid: str, reply: str):
        cur, _ = history_state[sid]
        history_state[sid] = (cur + 1, reply)
        asyncio.run(mc.handle_council_event({"type": "session.completed", "localSessionId": sid, "sessionId": sid, "harness": sessions[sid]["harness"]}))

    cid = mc.create_merge_council(user, name="Coverage Gate", max_rounds=3)["council"]["id"]
    mc.set_council_mediator(user, cid, "med", "codex")
    mc.add_council_member(user, cid, "m1", "claude")
    mc.add_council_member(user, cid, "m2", "agy")
    mc.start_merge_council(user, cid)

    # 1. Mediator omits overlapping `pipeline.py` in Phase 1 -> rejected by coverage gate!
    complete("med", '<MOSS_COUNCIL_PLAN>{"auto_mergeable": [], "clusters": [{"id": "C1", "title": "Docs", "files": ["other.py"], "involved_members": ["M1", "M2"]}]}</MOSS_COUNCIL_PLAN>')
    c = mc.get_merge_council(user, cid)
    assert c["state"] == "planning"
    assert "pipeline.py" in sent[-1][1]
    assert any(ev["kind"] == "coverage_retry" for ev in c["events"])

    # Mediator fixes plan to include `pipeline.py` -> advances to Round 1 stances
    complete("med", '<MOSS_COUNCIL_PLAN>{"auto_mergeable": [], "clusters": [{"id": "C1", "title": "Pipeline", "files": ["pipeline.py"], "involved_members": ["M1", "M2"]}]}</MOSS_COUNCIL_PLAN>')
    assert mc.get_merge_council(user, cid)["state"] == "debating_stances"

    # 2. Both members submit Round 1 stances -> Mediator tries to prematurely LOCK_READY in Round 1 (maxRounds=3)
    complete("m1", '<MOSS_MEMBER_STANCE>{"cluster_id": "C1", "member_id": "M1", "invariants": ["M1_RAW_INVARIANT"]}</MOSS_MEMBER_STANCE>')
    complete("m2", '<MOSS_MEMBER_STANCE>{"cluster_id": "C1", "member_id": "M2", "invariants": ["M2_RAW_INVARIANT"]}</MOSS_MEMBER_STANCE>')
    complete("med", '<MOSS_COUNCIL_PROPOSAL>' + json.dumps({
        "cluster_id": "C1",
        "round": 1,
        "status": "LOCK_READY",
        "proposal_summary": "Premature lock attempt",
        "dropped_from": {"M1": [], "M2": ["clamp retry"]},
        "contract_card": {"summary": "Unified pipeline", "file_actions": [{"file": "pipeline.py", "action": "keep strict"}], "invariants": ["x >= 0"]},
    }) + '</MOSS_COUNCIL_PROPOSAL>')

    c = mc.get_merge_council(user, cid)
    # Backend MUST enforce PROPOSE -> state is `challenging`, NOT locked/merging!
    assert c["state"] == "challenging"
    assert any(ev["kind"] == "round1_propose_enforced" for ev in c["events"])


def test_public_roundtable_challenge_prompt_and_compact_contract_card_ledger(tmp_path):
    _, wt_a, wt_b, wt_med, _ = _setup_multi_worktree_repo(tmp_path)
    council = {
        "id": "mc_roundtable",
        "maxRounds": 3,
        "members": [
            {"memberId": "M1", "role": "author", "harness": "claude", "displayName": "A", "cwd": str(wt_a), "gitBranch": "feat-a"},
            {"memberId": "M2", "role": "author", "harness": "codex", "displayName": "B", "cwd": str(wt_b), "gitBranch": "feat-b"},
        ],
        "context": {},
        "plan": {"clusters": [{"id": "C2", "title": "Core", "files": ["pipeline.py"], "involved_members": ["M1", "M2"]}]},
        "clusterState": {
            "C2": {
                "stances": {
                    "M1": {"invariants": ["M1_DIRECT_RAW_STANCE_MARKER"]},
                    "M2": {"invariants": ["M2_DIRECT_RAW_STANCE_MARKER"]},
                }
            }
        },
        "ledger": [],
        "currentRound": 1,
        "events": [],
    }
    proposal = {
        "proposal_summary": "Unified design",
        "adopted_from": {"M1": ["strict check"]},
        "dropped_from": {"M2": ["DROP_M2_CLAMP_MARKER"]},
        "contract_card": {
            "summary": "S " * 400,  # overly verbose input must be compacted
            "file_actions": [{"file": "pipeline.py", "action": "keep strict; drop clamp"}],
            "invariants": ["x < 0 raises ValueError"],
        },
        "upstream_amendments": [{"target_cluster": "C1", "gap": "missed zero case", "adjustment": "reject retry=0"}],
    }
    ch_prompt_for_m2 = mc.build_challenge_prompt(council, council["plan"]["clusters"][0], "M2", 1, proposal)
    assert "attachment to your own code" not in ch_prompt_for_m2
    assert "M1_DIRECT_RAW_STANCE_MARKER" in ch_prompt_for_m2
    assert "M2_DIRECT_RAW_STANCE_MARKER" not in ch_prompt_for_m2
    assert "DROP_M2_CLAMP_MARKER" in ch_prompt_for_m2
    assert "peer_rebuttals" in ch_prompt_for_m2

    # Verify Contract Card bounding & formatting
    card_text = mc._format_ledger([{
        "clusterId": "C2",
        "title": "Core",
        "decidedBy": "consensus",
        "summary": mc._compact_one_line(proposal["contract_card"]["summary"], mc._MAX_CONTRACT_SUMMARY_CHARS),
        "fileActions": proposal["contract_card"]["file_actions"],
        "invariants": proposal["contract_card"]["invariants"],
        "dropped": proposal["dropped_from"],
        "upstreamAmendments": proposal["upstream_amendments"],
    }])
    assert len(card_text) < 700
    assert "file_action [pipeline.py]: keep strict; drop clamp" in card_text
    assert "dropped[M2]: DROP_M2_CLAMP_MARKER" in card_text
    assert "amends [C1]: missed zero case => reject retry=0" in card_text


def test_phase3_rejects_hallucinated_bare_pass_conflict_markers_and_fake_exit_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_ORCHESTRATOR_DB", str(tmp_path / "orch_gate.sqlite3"))
    _, wt_a, wt_b, wt_med, _ = _setup_multi_worktree_repo(tmp_path)
    user = SimpleNamespace(user_id="user:alice", username="alice", is_admin=True)
    sessions = {
        "med": {"sessionId": "med", "localSessionId": "med", "harness": "codex", "cwd": str(wt_med), "title": "Med", "ownerUserId": "user:alice"},
        "m1": {"sessionId": "m1", "localSessionId": "m1", "harness": "claude", "cwd": str(wt_a), "title": "M1", "ownerUserId": "user:alice"},
        "m2": {"sessionId": "m2", "localSessionId": "m2", "harness": "agy", "cwd": str(wt_b), "title": "M2", "ownerUserId": "user:alice"},
    }
    sent: list[tuple[str, str]] = []
    history_state = {sid: (1, "") for sid in sessions}
    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", lambda sid, h=None: sessions.get(sid))
    monkeypatch.setattr("moss.ownership.can_read_session", lambda meta, u: True)
    monkeypatch.setattr(mc, "_resolve_live_session_id", lambda sid, h, p="", t="": sid)
    monkeypatch.setattr(mc, "_session_history_snapshot", lambda sid, h: history_state[sid])
    monkeypatch.setattr("moss.services.agent_sessions.send_agent_message", lambda sid, msg, h=None: (sent.append((sid, msg)) or {"success": True}))

    def complete(sid: str, reply: str):
        cur, _ = history_state[sid]
        history_state[sid] = (cur + 1, reply)
        asyncio.run(mc.handle_council_event({"type": "session.completed", "localSessionId": sid, "sessionId": sid, "harness": sessions[sid]["harness"]}))

    # Turn author_verify=False to isolate Phase 3 deterministic gates
    cid = mc.create_merge_council(user, name="Gate Test", author_verify=False)["council"]["id"]
    mc.set_council_mediator(user, cid, "med", "codex")
    mc.add_council_member(user, cid, "m1", "claude")
    mc.add_council_member(user, cid, "m2", "agy")
    mc.start_merge_council(user, cid)

    # Purely mechanical plan -> jumps straight into Phase 3 (`merging`)
    complete("med", '<MOSS_COUNCIL_PLAN>{"auto_mergeable": [{"files": ["pipeline.py"], "reason": "trivial"}], "clusters": []}</MOSS_COUNCIL_PLAN>')
    assert mc.get_merge_council(user, cid)["state"] == "merging"

    # Case A: Unresolved git conflict marker in wt_med/pipeline.py -> rejected!
    (wt_med / "pipeline.py").write_text("<<<<<<< HEAD\ndef produce(x): return x\n=======\n>>>>>>> feat-b\n", encoding="utf-8")
    complete("med", '<MOSS_MERGE_RESULT>{"status": "COMPLETED", "summary": "done", "tests_run": ["pytest -> pass"]}</MOSS_MERGE_RESULT>')
    c = mc.get_merge_council(user, cid)
    assert c["state"] == "merging", "Conflict markers must NOT be accepted as completed"
    assert "conflict markers" in sent[-1][1]

    # Clean conflict markers, but still emit bare hallucinated `"pytest -> pass"` after retry -> downgraded to completed_unverified (NEVER green completed!)
    (wt_med / "pipeline.py").write_text("def produce(x):\n    return x + 2\n", encoding="utf-8")
    complete("med", '<MOSS_MERGE_RESULT>{"status": "COMPLETED", "summary": "done", "tests_run": ["pytest -> pass"]}</MOSS_MERGE_RESULT>')
    c = mc.get_merge_council(user, cid)
    assert c["state"] == "completed_unverified"
    assert c["mergeResult"]["verificationStatus"] == "unverified"

    # Case B: Host log proves test exited non-zero (`[MOSS_EXIT=1]`) even though LLM lied `exit_code: 0` -> caught!
    bad_log = tmp_path / "bad_test.log"
    bad_log.write_text("FAILED tests/test_pipeline.py::test_neg\n[MOSS_EXIT=1]\n", encoding="utf-8")
    ok, hard_fail, issues, _ = mc._verify_phase3_tests_on_host(
        {"tests_run": [{"command": "pytest", "exit_code": 0, "log_path": str(bad_log)}]},
        started_at=0.0,
    )
    assert ok is False and hard_fail is True
    assert any("non-zero code 1" in it for it in issues)


def test_phase35_author_audit_breach_caps_at_one_fix_and_supports_skip_audit(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_ORCHESTRATOR_DB", str(tmp_path / "orch_audit.sqlite3"))
    _, wt_a, wt_b, wt_med, _ = _setup_multi_worktree_repo(tmp_path)
    user = SimpleNamespace(user_id="user:alice", username="alice", is_admin=True)
    sessions = {
        "med": {"sessionId": "med", "localSessionId": "med", "harness": "codex", "cwd": str(wt_med), "title": "Med", "ownerUserId": "user:alice"},
        "m1": {"sessionId": "m1", "localSessionId": "m1", "harness": "claude", "cwd": str(wt_a), "title": "M1", "ownerUserId": "user:alice"},
        "m2": {"sessionId": "m2", "localSessionId": "m2", "harness": "agy", "cwd": str(wt_b), "title": "M2", "ownerUserId": "user:alice"},
    }
    sent: list[tuple[str, str]] = []
    history_state = {sid: (1, "") for sid in sessions}
    monkeypatch.setattr("moss.services.agent_sessions.get_agent_session", lambda sid, h=None: sessions.get(sid))
    monkeypatch.setattr("moss.ownership.can_read_session", lambda meta, u: True)
    monkeypatch.setattr(mc, "_resolve_live_session_id", lambda sid, h, p="", t="": sid)
    monkeypatch.setattr(mc, "_session_history_snapshot", lambda sid, h: history_state[sid])
    monkeypatch.setattr("moss.services.agent_sessions.send_agent_message", lambda sid, msg, h=None: (sent.append((sid, msg)) or {"success": True}))

    def complete(sid: str, reply: str):
        cur, _ = history_state[sid]
        history_state[sid] = (cur + 1, reply)
        asyncio.run(mc.handle_council_event({"type": "session.completed", "localSessionId": sid, "sessionId": sid, "harness": sessions[sid]["harness"]}))

    cid = mc.create_merge_council(user, name="Audit Loop Cap", author_verify=True)["council"]["id"]
    mc.set_council_mediator(user, cid, "med", "codex")
    mc.add_council_member(user, cid, "m1", "claude")
    mc.add_council_member(user, cid, "m2", "agy")
    mc.start_merge_council(user, cid)
    complete("med", '<MOSS_COUNCIL_PLAN>{"auto_mergeable": [{"files": ["pipeline.py"], "reason": "ok"}], "clusters": []}</MOSS_COUNCIL_PLAN>')

    ev_dir = Path(mc._council_evidence_dir(cid, create=True))
    log1 = ev_dir / "t1.log"
    log1.write_text("4 passed\n[MOSS_EXIT=0]\n", encoding="utf-8")
    complete("med", '<MOSS_MERGE_RESULT>' + json.dumps({
        "status": "COMPLETED",
        "summary": "Initial merge",
        "tests_run": [{"command": "pytest", "exit_code": 0, "log_path": str(log1)}],
    }) + '</MOSS_MERGE_RESULT>')
    assert mc.get_merge_council(user, cid)["state"] == "verifying_merge"

    # M1 catches an omitted invariant (`BREACH`), M2 passes -> triggers 1 targeted Mediator fix!
    complete("m1", '<MOSS_MERGE_AUDIT>' + json.dumps({
        "member_id": "M1",
        "verdict": "BREACH",
        "breaches": [{"cluster_id": "C1", "contract_item": "strict validation", "location": "pipeline.py:2", "detail": "missing x < 0 guard"}],
    }) + '</MOSS_MERGE_AUDIT>')
    complete("m2", '<MOSS_MERGE_AUDIT>{"member_id": "M2", "verdict": "PASS", "breaches": []}</MOSS_MERGE_AUDIT>')

    c = mc.get_merge_council(user, cid)
    assert c["state"] == "merging"
    assert "missing x < 0 guard" in sent[-1][1]

    # Mediator applies fix and passes host log gate -> capped at 1 audit round, so it completes directly!
    log2 = ev_dir / "t2.log"
    log2.write_text("5 passed\n[MOSS_EXIT=0]\n", encoding="utf-8")
    complete("med", '<MOSS_MERGE_RESULT>' + json.dumps({
        "status": "COMPLETED",
        "summary": "Fixed x < 0 guard",
        "tests_run": [{"command": "pytest", "exit_code": 0, "log_path": str(log2)}],
    }) + '</MOSS_MERGE_RESULT>')
    assert mc.get_merge_council(user, cid)["state"] == "completed"

    # Also verify manual 1-click `skip_audit` escape hatch when an author runs out of quota
    mc.council_action(user, cid, "reset")
    mc.start_merge_council(user, cid)
    complete("med", '<MOSS_COUNCIL_PLAN>{"auto_mergeable": [{"files": ["pipeline.py"], "reason": "ok"}], "clusters": []}</MOSS_COUNCIL_PLAN>')
    log3 = ev_dir / "t3.log"
    log3.write_text("5 passed\n[MOSS_EXIT=0]\n", encoding="utf-8")
    complete("med", '<MOSS_MERGE_RESULT>' + json.dumps({
        "status": "COMPLETED",
        "summary": "Second run",
        "tests_run": [{"command": "pytest", "exit_code": 0, "log_path": str(log3)}],
    }) + '</MOSS_MERGE_RESULT>')
    assert mc.get_merge_council(user, cid)["state"] == "verifying_merge"
    skipped = mc.council_action(user, cid, "skip_audit")
    assert skipped["success"] is True and skipped["council"]["state"] == "completed"
    assert skipped["council"]["mergeResult"]["auditSkippedByUser"] is True
