"""Dispatching prompts to the mediator and members for each phase."""

from __future__ import annotations

import os
import time
from typing import Any

from .store import (
    _MAX_CONTRACT_SUMMARY_CHARS,
    _MAX_POST_MERGE_AUDITS,
    _append_event,
    _get_history_anchor,
    _git_status_fingerprint,
    _resolve_live_session_id,
)
from .prompts import (
    _compact_one_line,
    _council_evidence_dir,
    _normalize_dropped,
    _normalize_file_actions,
    _normalize_upstream_amendments,
    build_challenge_prompt,
    build_final_merge_prompt,
    build_post_merge_audit_prompt,
    build_round1_stance_prompt,
    build_synthesis_prompt,
)
from .crud import _save_council


# ---------------------------------------------------------------------------
# State Machine Execution
# ---------------------------------------------------------------------------

def _send_to_session(target: dict[str, Any], prompt: str) -> tuple[bool, str, int, str, str]:
    """Resolve live session id, record pre-send history cursor & reply fingerprint, and dispatch prompt."""
    from ..agents.control import send_agent_message

    harness = str(target.get("harness") or "")
    sid = str(target.get("sessionId") or "")
    pane_id = str(target.get("tmuxPaneId") or "")
    tmux_sess = str(target.get("tmuxSession") or "")
    live_sid = _resolve_live_session_id(sid, harness, pane_id, tmux_sess)
    cursor, reply_fp = _get_history_anchor(live_sid, harness)
    sent = send_agent_message(live_sid, prompt, harness)
    if not sent.get("success"):
        return False, live_sid, cursor, reply_fp, str(sent.get("error") or "Send failed")
    return True, live_sid, cursor, reply_fp, ""


def _pick_next_cluster(council: dict[str, Any]) -> dict[str, Any] | None:
    clusters = (council.get("plan") or {}).get("clusters") or []
    cstate = council.get("clusterState") or {}
    locked_ids = {cid for cid, st in cstate.items() if isinstance(st, dict) and st.get("status") == "locked"}
    for c in clusters:
        cid = str(c.get("id") or "")
        if not cid or cid in locked_ids:
            continue
        deps = [str(d) for d in (c.get("depends_on") or []) if str(d)]
        if all(d in locked_ids for d in deps):
            return c
    for c in clusters:
        cid = str(c.get("id") or "")
        if cid and cid not in locked_ids:
            return c
    return None


def _get_cluster(council: dict[str, Any], cluster_id: str) -> dict[str, Any] | None:
    for c in ((council.get("plan") or {}).get("clusters") or []):
        if str(c.get("id") or "") == cluster_id:
            return c
    return None


def _dispatch_cluster_round1(council: dict[str, Any], cluster: dict[str, Any]) -> dict[str, Any]:
    cid = str(cluster["id"])
    members_by_id = {m["memberId"]: m for m in (council.get("members") or [])}
    involved = [mid for mid in (cluster.get("involved_members") or []) if mid in members_by_id]
    if not involved:
        involved = list(members_by_id.keys())
        cluster = {**cluster, "involved_members": involved}

    pending: dict[str, dict[str, Any]] = {}
    events = list(council["events"])
    errors = []
    for mid in involved:
        m = members_by_id[mid]
        prompt = build_round1_stance_prompt(council, cluster, mid)
        ok, live_sid, cursor, reply_fp, err = _send_to_session(m, prompt)
        if not ok:
            errors.append(f"{mid}: {err}")
            continue
        m["sessionId"] = live_sid
        _, status_hash = _git_status_fingerprint(str(m.get("cwd") or ""))
        pending[mid] = {
            "sessionId": live_sid,
            "harness": m["harness"],
            "tmuxPaneId": m.get("tmuxPaneId") or "",
            "tmuxSession": m.get("tmuxSession") or "",
            "cursor": cursor,
            "replyFp": reply_fp,
            "statusHash": status_hash,
            "repaired": False,
        }
    if not pending:
        msg = "; ".join(errors) or "No reachable members for cluster"
        events = _append_event(events, "error", f"Cluster {cid} dispatch failed: {msg}")
        return _save_council(council["id"], state="failed", lastError=msg, events=events) or council

    cstate = dict(council.get("clusterState") or {})
    entry = dict(cstate.get(cid) or {})
    entry.update({"status": "active", "stances": {}, "proposals": [], "challengesByRound": {}, "dirtyWarnings": []})
    cstate[cid] = entry
    events = _append_event(events, "round1_dispatched", f"Cluster {cid} ({cluster.get('title')}): requested Round 1 stances from {', '.join(pending.keys())}")
    return _save_council(
        council["id"],
        state="debating_stances",
        activeClusterId=cid,
        currentRound=1,
        pendingMembers=pending,
        clusterState=cstate,
        members=list(members_by_id.values()),
        lastError="",
        events=events,
    ) or council


def _dispatch_mediator_synthesis(
    council: dict[str, Any],
    cluster: dict[str, Any],
    round_num: int,
    latest_challenges: dict[str, Any] | None = None,
    reopen_note: str = "",
) -> dict[str, Any]:
    cid = str(cluster["id"])
    cstate = council.get("clusterState") or {}
    stances = (cstate.get(cid) or {}).get("stances") or {}
    prompt = build_synthesis_prompt(council, cluster, round_num, stances, latest_challenges, reopen_note)
    med = dict(council.get("mediator") or {})
    ok, live_sid, cursor, reply_fp, err = _send_to_session(med, prompt)
    events = list(council["events"])
    if not ok:
        events = _append_event(events, "error", f"Mediator synthesis dispatch failed: {err}")
        return _save_council(council["id"], state="failed", lastError=err, events=events) or council
    med["sessionId"] = live_sid
    events = _append_event(events, "synthesizing", f"Cluster {cid} Round {round_num}: Mediator synthesizing proposal")
    return _save_council(
        council["id"],
        state="synthesizing",
        activeClusterId=cid,
        currentRound=round_num,
        mediator=med,
        mediatorCursor=cursor,
        pendingMembers={"_mediator_repaired": False, "_mediator_reply_fp": reply_fp},
        lastError="",
        events=events,
    ) or council


def _dispatch_member_challenges(
    council: dict[str, Any],
    cluster: dict[str, Any],
    round_num: int,
    proposal: dict[str, Any],
) -> dict[str, Any]:
    cid = str(cluster["id"])
    members_by_id = {m["memberId"]: m for m in (council.get("members") or [])}
    involved = [mid for mid in (cluster.get("involved_members") or []) if mid in members_by_id]
    if not involved:
        involved = list(members_by_id.keys())

    pending: dict[str, dict[str, Any]] = {}
    events = list(council["events"])
    for mid in involved:
        m = members_by_id[mid]
        prompt = build_challenge_prompt(council, cluster, mid, round_num, proposal)
        ok, live_sid, cursor, reply_fp, err = _send_to_session(m, prompt)
        if not ok:
            events = _append_event(events, "warning", f"Challenge send to {mid} failed: {err}")
            continue
        m["sessionId"] = live_sid
        _, status_hash = _git_status_fingerprint(str(m.get("cwd") or ""))
        pending[mid] = {
            "sessionId": live_sid,
            "harness": m["harness"],
            "tmuxPaneId": m.get("tmuxPaneId") or "",
            "tmuxSession": m.get("tmuxSession") or "",
            "cursor": cursor,
            "replyFp": reply_fp,
            "statusHash": status_hash,
            "repaired": False,
        }
    if not pending:
        events = _append_event(events, "error", f"Cluster {cid} Round {round_num}: no members reachable for challenge")
        return _save_council(council["id"], state="failed", lastError="No members reachable", events=events) or council
    events = _append_event(events, "challenging", f"Cluster {cid} Round {round_num}: cross-debate sent to {', '.join(pending.keys())}")
    return _save_council(
        council["id"],
        state="challenging",
        activeClusterId=cid,
        currentRound=round_num,
        pendingMembers=pending,
        members=list(members_by_id.values()),
        lastError="",
        events=events,
    ) or council


def _dispatch_final_merge(
    council: dict[str, Any],
    consultation_reply: str = "",
    audit_breaches: str = "",
) -> dict[str, Any]:
    med = dict(council.get("mediator") or {})
    ev_dir = _council_evidence_dir(council["id"], create=True)
    started_at = time.time()
    prompt = build_final_merge_prompt(
        council,
        consultation_reply=consultation_reply,
        audit_breaches=audit_breaches,
        evidence_dir=ev_dir,
    )
    ok, live_sid, cursor, reply_fp, err = _send_to_session(med, prompt)
    events = list(council["events"])
    if not ok:
        events = _append_event(events, "error", f"Final merge dispatch failed: {err}")
        return _save_council(council["id"], state="failed", lastError=err, events=events) or council
    med["sessionId"] = live_sid
    label_msg = (
        "Post-merge author audit reported breaches -> Mediator applying targeted fix"
        if audit_breaches
        else "All clusters locked -> Mediator executing final merge & host-verified testing"
    )
    events = _append_event(events, "merging", label_msg)
    return _save_council(
        council["id"],
        state="merging",
        activeClusterId="",
        mediator=med,
        mediatorCursor=cursor,
        pendingMembers={
            "_mediator_repaired": False,
            "_merge_gate_repaired": False,
            "_mediator_reply_fp": reply_fp,
            "_phase3_started_at": started_at,
            "_evidence_dir": ev_dir,
        },
        deadlock={},
        lastError="",
        events=events,
    ) or council


def _finalize_council_merge(
    council: dict[str, Any],
    merge_result: dict[str, Any],
    *,
    mediator_cursor: int | None = None,
    event_note: str = "",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    mres = dict(merge_result or {})
    m_status = str(mres.get("status") or "COMPLETED").strip().upper()
    if m_status == "FAILED":
        final_state = "failed"
        mres["verificationStatus"] = "failed"
    elif m_status == "COMPLETED_UNVERIFIED" or mres.get("verificationStatus") == "unverified":
        final_state = "completed_unverified"
        mres["status"] = "COMPLETED_UNVERIFIED"
        mres["verificationStatus"] = "unverified"
    else:
        final_state = "completed"
        mres["status"] = "COMPLETED"
        mres["verificationStatus"] = "verified"

    note = event_note or f"Final merge {final_state}: {str(mres.get('summary') or '')[:180]}"
    events = _append_event(council["events"], final_state, note)
    save_kwargs: dict[str, Any] = {
        "state": final_state,
        "activeClusterId": "",
        "mergeResult": mres,
        "pendingMembers": {},
        "events": events,
    }
    if mediator_cursor is not None:
        save_kwargs["mediatorCursor"] = mediator_cursor
    if final_state != "failed":
        save_kwargs["lastError"] = ""
    saved = _save_council(council["id"], **save_kwargs) or council

    if final_state == "completed":
        notif_summary = f"合并框「{saved['name']}」已完成协同合并与宿主机验证"
    elif final_state == "completed_unverified":
        notif_summary = f"合并框「{saved['name']}」已完成代码合并（测试未在宿主机验真，请人工确认）"
    else:
        notif_summary = f"合并框「{saved['name']}」合并验证失败：{saved.get('lastError') or str(mres.get('summary') or '')[:80]}"

    bus_events = [{
        "type": "orchestrator.council_completed",
        "councilId": saved["id"],
        "sessionId": saved["mediator"].get("sessionId") or "",
        "localSessionId": saved["mediator"].get("sessionId") or "",
        "harness": saved["mediator"].get("harness") or "",
        "cwdShort": os.path.basename(saved["mediator"].get("cwd") or "") or saved["name"],
        "ownerUserId": saved["ownerUserId"],
        "ownerUsername": saved["ownerUsername"],
        "summary": notif_summary,
    }]
    return saved, bus_events


def _dispatch_author_merge_audit(
    council: dict[str, Any],
    merge_result: dict[str, Any],
    new_cursor: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Phase 3.5: Single-round parallel read-only code spot-check by author members."""
    if not bool(council.get("authorVerify", True)) or int(council.get("auditCount") or 0) >= _MAX_POST_MERGE_AUDITS:
        return _finalize_council_merge(council, merge_result, mediator_cursor=new_cursor)

    authors = [
        m for m in (council.get("members") or [])
        if str(m.get("role") or "author") != "advisor" and m.get("sessionId")
    ]
    if not authors:
        return _finalize_council_merge(council, merge_result, mediator_cursor=new_cursor)

    working = {**council, "mergeResult": merge_result}
    med_cwd = str((council.get("mediator") or {}).get("cwd") or "")
    _, med_hash = _git_status_fingerprint(med_cwd)
    pending: dict[str, dict[str, Any]] = {}
    events = list(council["events"])
    members_by_id = {m["memberId"]: dict(m) for m in (council.get("members") or [])}

    for m in authors:
        mid = m["memberId"]
        prompt = build_post_merge_audit_prompt(working, mid)
        ok, live_sid, cur, rfp, err = _send_to_session(m, prompt)
        if not ok:
            events = _append_event(events, "warning", f"Post-merge audit dispatch to {mid} failed: {err}")
            continue
        members_by_id[mid]["sessionId"] = live_sid
        _, sh = _git_status_fingerprint(str(m.get("cwd") or ""))
        pending[mid] = {
            "sessionId": live_sid,
            "harness": m["harness"],
            "tmuxPaneId": m.get("tmuxPaneId") or "",
            "tmuxSession": m.get("tmuxSession") or "",
            "cursor": cur,
            "replyFp": rfp,
            "statusHash": sh,
            "medStatusHash": med_hash,
            "repaired": False,
        }

    if not pending:
        mres = {**merge_result, "auditSkippedReason": "No author sessions reachable"}
        return _finalize_council_merge({**council, "events": events}, mres, mediator_cursor=new_cursor)

    events = _append_event(
        events,
        "verifying_merge",
        f"Phase 3.5: dispatched 1-pass post-merge code audit to {', '.join(pending.keys())}",
    )
    saved = _save_council(
        council["id"],
        state="verifying_merge",
        activeClusterId="",
        auditCount=int(council.get("auditCount") or 0) + 1,
        mediatorCursor=new_cursor,
        members=list(members_by_id.values()),
        pendingMembers=pending,
        mergeResult=merge_result,
        lastError="",
        events=events,
    ) or council
    return saved, []


def _lock_cluster_and_advance(
    council: dict[str, Any],
    cluster: dict[str, Any],
    *,
    decision_text: str,
    decided_by: str,
    proposal: dict[str, Any] | None = None,
    adopted_from: dict | None = None,
    dropped_from: Any = None,
    tradeoffs: list | None = None,
    coupling_constraints: list | None = None,
    upstream_amendments: list | None = None,
    dissent: list | None = None,
) -> dict[str, Any]:
    cid = str(cluster["id"])
    prop = proposal if isinstance(proposal, dict) else {}
    card = prop.get("contract_card") if isinstance(prop.get("contract_card"), dict) else {}

    raw_summary = str(card.get("summary") or decision_text or prop.get("final_decision") or prop.get("proposal_summary") or "").strip()
    summary = _compact_one_line(raw_summary, _MAX_CONTRACT_SUMMARY_CHARS)
    file_actions = _normalize_file_actions(card.get("file_actions"))
    raw_invariants = card.get("invariants") if isinstance(card.get("invariants"), list) else (coupling_constraints or prop.get("coupling_constraints") or [])
    invariants = [_compact_one_line(x, 240) for x in raw_invariants if str(x or "").strip()][:8]
    dropped = _normalize_dropped(dropped_from if dropped_from is not None else (prop.get("dropped_from") or card.get("dropped")))

    merged_amendments: list[dict[str, str]] = []
    seen_am: set[tuple[str, str, str]] = set()
    for am in _normalize_upstream_amendments(prop.get("upstream_amendments")) + _normalize_upstream_amendments(upstream_amendments):
        key = (am["target_cluster"], am["gap"], am["adjustment"])
        if key not in seen_am:
            seen_am.add(key)
            merged_amendments.append(am)

    ledger = [item for item in (council.get("ledger") or []) if item.get("clusterId") != cid]
    entry = {
        "clusterId": cid,
        "title": cluster.get("title") or cid,
        "summary": summary,
        "decision": summary,
        "fileActions": file_actions,
        "invariants": invariants,
        "couplingConstraints": invariants,
        "dropped": dropped,
        "adoptedFrom": adopted_from if adopted_from is not None else (prop.get("adopted_from") or {}),
        "tradeoffs": tradeoffs if tradeoffs is not None else (prop.get("tradeoffs") or []),
        "upstreamAmendments": merged_amendments,
        "dissent": dissent or [],
        "decidedBy": decided_by,
        "round": int(council.get("currentRound") or 1),
        "lockedAt": time.time(),
    }
    ledger.append(entry)
    cstate = dict(council.get("clusterState") or {})
    st = dict(cstate.get(cid) or {})
    st["status"] = "locked"
    st["lockedDecision"] = entry
    cstate[cid] = st
    events = _append_event(council["events"], "cluster_locked", f"Locked {cid} Contract Card ({decided_by})")
    updated = _save_council(
        council["id"],
        ledger=ledger,
        clusterState=cstate,
        deadlock={},
        pendingMembers={},
        events=events,
    ) or council

    nxt = _pick_next_cluster(updated)
    if nxt is not None:
        return _dispatch_cluster_round1(updated, nxt)
    return _dispatch_final_merge(updated)
