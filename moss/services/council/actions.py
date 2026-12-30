"""Public council actions: start, deadlock resolution and user actions (pause, reset, skip_audit, check_progress)."""

from __future__ import annotations

from typing import Any

from .store import _append_event
from .git_context import collect_council_git_context
from .prompts import build_phase1_plan_prompt
from .crud import _save_council, _with_worktrees, get_merge_council
from .dispatch import (
    _dispatch_mediator_synthesis,
    _finalize_council_merge,
    _get_cluster,
    _lock_cluster_and_advance,
    _send_to_session,
)
from .polling import _poll_council_replies_sync


def start_merge_council(user, council_id: str) -> dict[str, Any]:
    """Snapshot all participants' git diffs (incl. uncommitted) and start Phase 1 -> auto-debate."""
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    med = council.get("mediator") or {}
    if not med.get("sessionId"):
        return {"success": False, "error": "Assign a Mediator in the top slot first"}
    members = council.get("members") or []
    if len(members) < 2:
        return {"success": False, "error": "Add at least 2 agents into the member slots before starting"}

    ctx = collect_council_git_context(members, med)
    refreshed_members = []
    for m in members:
        d = (ctx.get("memberDiffs") or {}).get(m["memberId"]) or {}
        refreshed_members.append({
            **m,
            "role": d.get("role") or m.get("role") or "advisor",
            "gitBranch": d.get("branch") or m.get("gitBranch") or "",
            "gitHead": d.get("head") or m.get("gitHead") or "",
            "gitDirty": bool(d.get("dirty")),
            "gitStatusHash": d.get("statusHash") or "",
        })

    working = _save_council(
        council_id,
        members=refreshed_members,
        context=ctx,
        plan={},
        activeClusterId="",
        currentRound=0,
        reopenCount=0,
        consultationCount=0,
        auditCount=0,
        pendingMembers={},
        clusterState={},
        ledger=[],
        deadlock={},
        mergeResult={},
        lastError="",
    ) or council

    prompt = build_phase1_plan_prompt(working)
    ok, live_sid, cursor, reply_fp, err = _send_to_session(med, prompt)
    if not ok:
        events = _append_event(working["events"], "error", f"Phase 1 dispatch failed: {err}")
        saved = _save_council(council_id, state="failed", lastError=err, events=events)
        return {"success": False, "error": err, "council": saved}

    med = {**med, "sessionId": live_sid}
    events = _append_event(
        working["events"],
        "planning",
        f"Phase 1 started (base={ctx.get('baseSha') or 'n/a'}, {len(refreshed_members)} members)",
    )
    saved = _save_council(
        council_id,
        state="planning",
        mediator=med,
        mediatorCursor=cursor,
        pendingMembers={
            "_mediator_repaired": False,
            "_plan_coverage_repaired": False,
            "_mediator_reply_fp": reply_fp,
        },
        events=events,
    )
    return {"success": True, "council": saved}


def resolve_council_deadlock(
    user,
    council_id: str,
    *,
    option_id: str = "",
    custom_decision: str = "",
    resume_debate: bool = False,
) -> dict[str, Any]:
    """Human Tie-Break on a deadlocked cluster (or grant +1 debate round)."""
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    if council["state"] != "awaiting_human":
        return {"success": False, "error": f"Council is not awaiting human decision (state={council['state']})"}
    cid = council.get("activeClusterId") or (council.get("deadlock") or {}).get("clusterId") or ""
    cluster = _get_cluster(council, cid)
    if not cluster:
        return {"success": False, "error": "Active cluster not found"}

    if resume_debate:
        new_max = int(council.get("maxRounds") or 3) + 1
        note = (custom_decision or "").strip()
        events = _append_event(council["events"], "human_extra_round", f"Human granted extra debate round on {cid}" + (f": {note[:120]}" if note else ""))
        updated = _save_council(council_id, maxRounds=new_max, deadlock={}, events=events) or council
        cstate = updated.get("clusterState") or {}
        last_round = int(updated.get("currentRound") or 1)
        last_ch = ((cstate.get(cid) or {}).get("challengesByRound") or {}).get(str(last_round)) or {}
        res = _dispatch_mediator_synthesis(
            updated,
            cluster,
            last_round + 1,
            latest_challenges=last_ch,
            reopen_note=f"Human guidance for extra round: {note}" if note else "",
        )
        return {"success": True, "council": res}

    deadlock = council.get("deadlock") or {}
    options = deadlock.get("options") or []
    picked = next((o for o in options if str(o.get("id") or "") == option_id), None) if option_id else None
    parts = []
    if picked:
        parts.append(f"Selected option {picked.get('id')} ({picked.get('title')}): favors {picked.get('favors') or 'synthesis'}. Pros: {picked.get('pros') or ''}")
    if (custom_decision or "").strip():
        parts.append(f"Human directive: {custom_decision.strip()}")
    if not parts:
        return {"success": False, "error": "Choose an option or enter a custom decision"}

    proposals = ((council.get("clusterState") or {}).get(cid) or {}).get("proposals") or []
    latest_prop = proposals[-1] if proposals else {}
    res = _lock_cluster_and_advance(
        council,
        cluster,
        decision_text=" ".join(parts),
        decided_by="human_tiebreak",
        proposal=latest_prop,
        tradeoffs=[f"Resolved deadlock on {cid} by human tie-break"],
    )
    return {"success": True, "council": res}


def council_action(user, council_id: str, action: str) -> dict[str, Any]:
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    act = (action or "").strip().lower()
    if act == "pause":
        events = _append_event(council["events"], "paused", "Paused by user")
        return {"success": True, "council": _save_council(council_id, state="paused", events=events)}
    if act == "reset":
        events = _append_event(council["events"], "reset", "Reset to draft state")
        saved = _save_council(
            council_id,
            state="draft",
            plan={},
            activeClusterId="",
            currentRound=0,
            reopenCount=0,
            consultationCount=0,
            auditCount=0,
            pendingMembers={},
            clusterState={},
            ledger=[],
            deadlock={},
            mergeResult={},
            lastError="",
            events=events,
        )
        return {"success": True, "council": saved}
    if act == "skip_audit":
        if council["state"] != "verifying_merge":
            return {"success": False, "error": f"Council is not awaiting post-merge author audit (state={council['state']})"}
        mres = dict(council.get("mergeResult") or {})
        mres["auditSkippedByUser"] = True
        saved, _ = _finalize_council_merge(
            council,
            mres,
            event_note="Skipped post-merge author audit by user -> finalized merge",
        )
        return {"success": True, "council": _with_worktrees(saved)}
    if act == "check_progress":
        updated, _ = _poll_council_replies_sync(council_id)
        return {"success": True, "council": _with_worktrees(updated or council)}
    return {"success": False, "error": f"Unknown action: {action}"}
