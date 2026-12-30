"""Processing mediator and member replies into council state transitions."""

from __future__ import annotations

import os
from typing import Any

from .tags import extract_tagged_json
from .store import _MAX_PHASE3_CONSULTATIONS, _MAX_REOPENS, _append_event, _git_status_fingerprint
from .prompts import (
    _council_evidence_dir,
    _normalize_upstream_amendments,
    build_format_repair_prompt,
    build_merge_verification_repair_prompt,
    build_phase3_consultation_prompt,
    build_plan_coverage_repair_prompt,
)
from .crud import _save_council
from .verify import (
    _find_missing_overlap_files,
    _verify_phase3_tests_on_host,
    _verify_worktree_no_conflicts,
)
from .dispatch import (
    _dispatch_author_merge_audit,
    _dispatch_cluster_round1,
    _dispatch_final_merge,
    _dispatch_mediator_synthesis,
    _dispatch_member_challenges,
    _finalize_council_merge,
    _get_cluster,
    _lock_cluster_and_advance,
    _pick_next_cluster,
    _send_to_session,
)


# ---------------------------------------------------------------------------
# Event-Driven Reply Processing
# ---------------------------------------------------------------------------

def _matches_target(target: dict[str, Any], sid: str, harness: str, pane_id: str) -> bool:
    if not target:
        return False
    t_h = str(target.get("harness") or "").lower()
    e_h = (harness or "").lower()
    if t_h and e_h and t_h != e_h:
        return False
    if sid and target.get("sessionId") == sid:
        return True
    if pane_id and target.get("tmuxPaneId") and target.get("tmuxPaneId") == pane_id:
        return True
    return False


def _process_mediator_reply(council: dict[str, Any], reply: str, new_cursor: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Process a completed reply from the Mediator. Returns (updated_council, bus_events)."""
    state = council["state"]
    bus_events: list[dict[str, Any]] = []
    pending_meta = dict(council.get("pendingMembers") or {})
    repaired = bool(pending_meta.get("_mediator_repaired"))

    if state == "planning":
        parsed = extract_tagged_json(reply, "MOSS_COUNCIL_PLAN")
        if not parsed:
            if not repaired:
                ok, _, cur, rfp, _ = _send_to_session(council["mediator"], build_format_repair_prompt("MOSS_COUNCIL_PLAN"))
                if ok:
                    events = _append_event(council["events"], "format_retry", "Requested Mediator to re-emit <MOSS_COUNCIL_PLAN> JSON")
                    return (
                        _save_council(
                            council["id"],
                            mediatorCursor=cur,
                            pendingMembers={**pending_meta, "_mediator_repaired": True, "_mediator_reply_fp": rfp},
                            events=events,
                        )
                        or council
                    ), bus_events
            events = _append_event(council["events"], "error", "Failed to parse <MOSS_COUNCIL_PLAN> from Mediator")
            return (_save_council(council["id"], state="failed", lastError="Invalid <MOSS_COUNCIL_PLAN> JSON", events=events) or council), bus_events

        raw_clusters = parsed.get("clusters")
        clusters: list[Any] = raw_clusters if isinstance(raw_clusters, list) else []
        raw_auto = parsed.get("auto_mergeable")
        auto_mergeable: list[Any] = raw_auto if isinstance(raw_auto, list) else []
        clean_clusters: list[dict[str, Any]] = []
        for idx, c in enumerate(clusters):
            if not isinstance(c, dict):
                continue
            cc = dict(c)
            cc["id"] = str(cc.get("id") or f"C{idx + 1}")
            cc["title"] = str(cc.get("title") or cc["id"])
            cc["depends_on"] = [str(d) for d in (cc.get("depends_on") or []) if str(d)]
            clean_clusters.append(cc)
        plan = {"auto_mergeable": auto_mergeable, "clusters": clean_clusters}

        # Deterministic Phase 1 Overlap Coverage Gate: zero overlapping files may be omitted
        missing_overlaps = _find_missing_overlap_files(council, plan)
        if missing_overlaps:
            if not bool(pending_meta.get("_plan_coverage_repaired")):
                ok, _, cur, rfp, _ = _send_to_session(
                    council["mediator"],
                    build_plan_coverage_repair_prompt(missing_overlaps),
                )
                if ok:
                    events = _append_event(
                        council["events"],
                        "coverage_retry",
                        f"Phase 1 plan omitted overlapping file(s) ({', '.join(missing_overlaps[:6])}); requested completion",
                    )
                    return (
                        _save_council(
                            council["id"],
                            mediatorCursor=cur,
                            pendingMembers={
                                **pending_meta,
                                "_plan_coverage_repaired": True,
                                "_mediator_reply_fp": rfp,
                            },
                            events=events,
                        )
                        or council
                    ), bus_events
            # Fallback after retry: deterministically synthesize a catch-all cluster so no file is dropped
            overlap_map = (council.get("context") or {}).get("overlapFiles") or {}
            involved_set: list[str] = []
            for mf in missing_overlaps:
                for mid in (overlap_map.get(mf) or []):
                    if mid not in involved_set:
                        involved_set.append(mid)
            auto_cid = f"C{len(clean_clusters) + 1}"
            clean_clusters.append({
                "id": auto_cid,
                "title": "Remaining overlapping files",
                "depends_on": [c["id"] for c in clean_clusters[-1:]] if clean_clusters else [],
                "involved_members": involved_set or [m["memberId"] for m in (council.get("members") or [])],
                "files": missing_overlaps,
                "why_coupled": "Overlapping files automatically added by Phase 1 coverage gate",
                "divergences_summary": "Multi-participant edits on overlapping files omitted from initial plan",
                "questions_by_member": {},
            })
            plan = {"auto_mergeable": auto_mergeable, "clusters": clean_clusters}

        events = _append_event(
            council["events"],
            "plan_ready",
            f"Mediator identified {len(clean_clusters)} coupled cluster(s) and {len(auto_mergeable)} auto-mergeable item(s)",
        )
        updated = _save_council(council["id"], plan=plan, mediatorCursor=new_cursor, pendingMembers={}, events=events) or council
        if not clean_clusters:
            return _dispatch_final_merge(updated), bus_events
        nxt = _pick_next_cluster(updated)
        return (_dispatch_cluster_round1(updated, nxt) if nxt else _dispatch_final_merge(updated)), bus_events

    if state == "synthesizing":
        cid = council["activeClusterId"]
        cluster = _get_cluster(council, cid)
        if not cluster:
            return (_save_council(council["id"], state="failed", lastError="Active cluster missing") or council), bus_events
        parsed = extract_tagged_json(reply, "MOSS_COUNCIL_PROPOSAL")
        if not parsed:
            if not repaired:
                ok, _, cur, rfp, _ = _send_to_session(council["mediator"], build_format_repair_prompt("MOSS_COUNCIL_PROPOSAL"))
                if ok:
                    events = _append_event(council["events"], "format_retry", f"Requested Mediator to re-emit <MOSS_COUNCIL_PROPOSAL> for {cid}")
                    return (_save_council(council["id"], mediatorCursor=cur, pendingMembers={"_mediator_repaired": True, "_mediator_reply_fp": rfp}, events=events) or council), bus_events
            events = _append_event(council["events"], "error", f"Failed to parse <MOSS_COUNCIL_PROPOSAL> for {cid}")
            return (_save_council(council["id"], state="failed", lastError="Invalid <MOSS_COUNCIL_PROPOSAL> JSON", events=events) or council), bus_events

        cstate = dict(council.get("clusterState") or {})
        st = dict(cstate.get(cid) or {})
        proposals = list(st.get("proposals") or [])
        proposals.append(parsed)
        st["proposals"] = proposals
        cstate[cid] = st
        updated = _save_council(council["id"], clusterState=cstate, mediatorCursor=new_cursor, pendingMembers={}) or council

        p_status = str(parsed.get("status") or "PROPOSE").strip().upper()
        round_num = int(updated.get("currentRound") or 1)
        max_rounds = int(updated.get("maxRounds") or 3)
        # Hard anti-pseudo-consensus rule: Round 1 cannot skip member confirmation when max_rounds > 1
        if p_status == "LOCK_READY" and round_num <= 1 and max_rounds > 1:
            p_status = "PROPOSE"
            events = _append_event(updated["events"], "round1_propose_enforced", f"Cluster {cid}: enforced Round 1 member confirmation before locking")
            updated = _save_council(updated["id"], events=events) or updated

        if p_status == "LOCK_READY":
            dec = str(
                ((parsed.get("contract_card") or {}).get("summary") if isinstance(parsed.get("contract_card"), dict) else "")
                or parsed.get("final_decision")
                or parsed.get("proposal_summary")
                or ""
            ).strip()
            return _lock_cluster_and_advance(
                updated,
                cluster,
                decision_text=dec,
                decided_by="consensus",
                proposal=parsed,
            ), bus_events

        if p_status == "DEADLOCK":
            raw_opts = parsed.get("deadlock_options")
            options: list[Any] = raw_opts if isinstance(raw_opts, list) else []
            rec = str(parsed.get("mediator_recommendation") or "").strip()
            if updated["deadlockPolicy"] == "mediator_tiebreak":
                dec = str(
                    ((parsed.get("contract_card") or {}).get("summary") if isinstance(parsed.get("contract_card"), dict) else "")
                    or parsed.get("final_decision")
                    or rec
                    or parsed.get("proposal_summary")
                    or "Mediator tie-break applied"
                ).strip()
                events = _append_event(updated["events"], "mediator_tiebreak", f"Deadlock on {cid} auto-resolved by Mediator tie-break")
                updated = _save_council(updated["id"], events=events) or updated
                return _lock_cluster_and_advance(
                    updated,
                    cluster,
                    decision_text=dec,
                    decided_by="mediator_tiebreak",
                    proposal=parsed,
                    dissent=[{"note": f"Deadlock tie-break; options considered: {len(options)}"}],
                ), bus_events
            deadlock_card = {
                "clusterId": cid,
                "clusterTitle": cluster.get("title") or cid,
                "round": round_num,
                "proposalSummary": parsed.get("proposal_summary") or "",
                "options": options,
                "mediatorRecommendation": rec,
                "peerArguments": parsed.get("peer_arguments_relay") or {},
            }
            st["status"] = "deadlocked"
            cstate[cid] = st
            events = _append_event(updated["events"], "deadlock", f"Cluster {cid} reached deadlock after Round {round_num}; awaiting human tie-break")
            saved = _save_council(updated["id"], state="awaiting_human", clusterState=cstate, deadlock=deadlock_card, events=events) or updated
            bus_events.append({
                "type": "orchestrator.council_attention",
                "councilId": saved["id"],
                "sessionId": saved["mediator"].get("sessionId") or "",
                "localSessionId": saved["mediator"].get("sessionId") or "",
                "harness": saved["mediator"].get("harness") or "",
                "cwdShort": os.path.basename(saved["mediator"].get("cwd") or "") or saved["name"],
                "ownerUserId": saved["ownerUserId"],
                "ownerUsername": saved["ownerUsername"],
                "summary": f"合并框「{saved['name']}」在议题 {cid} 陷入僵局，需你拍板裁决",
            })
            return saved, bus_events

        return _dispatch_member_challenges(updated, cluster, round_num, parsed), bus_events

    if state == "merging":
        parsed = extract_tagged_json(reply, "MOSS_MERGE_RESULT")
        if not parsed:
            if not repaired:
                ok, _, cur, rfp, _ = _send_to_session(council["mediator"], build_format_repair_prompt("MOSS_MERGE_RESULT"))
                if ok:
                    events = _append_event(council["events"], "format_retry", "Requested Mediator to re-emit <MOSS_MERGE_RESULT>")
                    return (
                        _save_council(
                            council["id"],
                            mediatorCursor=cur,
                            pendingMembers={**pending_meta, "_mediator_repaired": True, "_mediator_reply_fp": rfp},
                            events=events,
                        )
                        or council
                    ), bus_events
            events = _append_event(council["events"], "error", "Failed to parse <MOSS_MERGE_RESULT> from Mediator after retry")
            return (
                _save_council(
                    council["id"],
                    state="failed",
                    lastError="Invalid or missing <MOSS_MERGE_RESULT> JSON",
                    mediatorCursor=new_cursor,
                    pendingMembers={},
                    events=events,
                )
                or council
            ), bus_events

        m_status = str(parsed.get("status") or "COMPLETED").strip().upper()
        if m_status == "NEEDS_CONSULTATION" and int(council.get("consultationCount") or 0) < _MAX_PHASE3_CONSULTATIONS:
            raw_consult = parsed.get("consultation_needed")
            consult: dict[str, Any] = raw_consult if isinstance(raw_consult, dict) else {}
            q = str(consult.get("question") or "").strip()
            raw_mids = consult.get("members")
            target_mids = [str(m) for m in (raw_mids if isinstance(raw_mids, list) else []) if str(m)]
            members_by_id = {m["memberId"]: m for m in (council.get("members") or [])}
            pending: dict[str, dict[str, Any]] = {}
            for mid in (target_mids or list(members_by_id.keys())[:1]):
                m = members_by_id.get(mid)
                if not m:
                    continue
                ok, live_sid, cur, rfp, _ = _send_to_session(m, build_phase3_consultation_prompt(council, mid, q or "Please diagnose the runtime test failure."))
                if ok:
                    _, sh = _git_status_fingerprint(str(m.get("cwd") or ""))
                    pending[mid] = {"sessionId": live_sid, "harness": m["harness"], "tmuxPaneId": m.get("tmuxPaneId") or "", "tmuxSession": m.get("tmuxSession") or "", "cursor": cur, "replyFp": rfp, "statusHash": sh}
            if pending:
                events = _append_event(council["events"], "consulting", f"Post-merge runtime consultation dispatched to {', '.join(pending.keys())}")
                return (
                    _save_council(
                        council["id"],
                        state="consulting",
                        consultationCount=int(council.get("consultationCount") or 0) + 1,
                        pendingMembers=pending,
                        mergeResult=parsed,
                        events=events,
                    )
                    or council
                ), bus_events

        if m_status == "FAILED":
            saved = _save_council(council["id"], lastError=str(parsed.get("summary") or "Merge failed")[:240]) or council
            return _finalize_council_merge(saved, parsed, mediator_cursor=new_cursor)

        # Deterministic Gate 1: Zero unresolved git conflict markers in Mediator working directory
        med_cwd = str((council.get("mediator") or {}).get("cwd") or "")
        ev_dir = str(pending_meta.get("_evidence_dir") or _council_evidence_dir(council["id"], create=True))
        started_at = float(pending_meta.get("_phase3_started_at") or 0.0)
        gate_repaired = bool(pending_meta.get("_merge_gate_repaired"))

        conflict_issues = _verify_worktree_no_conflicts(med_cwd)
        if conflict_issues:
            if not gate_repaired:
                ok, _, cur, rfp, _ = _send_to_session(
                    council["mediator"],
                    build_merge_verification_repair_prompt(conflict_issues, ev_dir),
                )
                if ok:
                    events = _append_event(council["events"], "merge_gate_retry", f"Phase 3 conflict check failed: {'; '.join(conflict_issues)}")
                    return (
                        _save_council(
                            council["id"],
                            mediatorCursor=cur,
                            pendingMembers={**pending_meta, "_merge_gate_repaired": True, "_mediator_reply_fp": rfp},
                            events=events,
                        )
                        or council
                    ), bus_events
            err_msg = "; ".join(conflict_issues)
            failed_council = _save_council(council["id"], lastError=err_msg) or council
            return _finalize_council_merge(
                failed_council,
                {**parsed, "status": "FAILED", "gateErrors": conflict_issues},
                mediator_cursor=new_cursor,
                event_note=f"Final merge failed conflict check: {err_msg[:180]}",
            )

        # Deterministic Gate 2: Host-side test log verification (blocks hallucinated 'pytest -> pass')
        enriched_result = dict(parsed)
        if m_status == "COMPLETED_UNVERIFIED":
            enriched_result["verificationStatus"] = "unverified"
            enriched_result["unverified_reason"] = str(parsed.get("unverified_reason") or "Reported COMPLETED_UNVERIFIED by Mediator").strip()
        else:
            verified_ok, hard_fail, test_issues, norm_tests = _verify_phase3_tests_on_host(parsed, started_at)
            if norm_tests:
                enriched_result["tests_run"] = norm_tests
            if not verified_ok:
                if not gate_repaired:
                    ok, _, cur, rfp, _ = _send_to_session(
                        council["mediator"],
                        build_merge_verification_repair_prompt(test_issues, ev_dir),
                    )
                    if ok:
                        events = _append_event(
                            council["events"],
                            "test_verify_retry",
                            f"Rejected unverified/failing Phase 3 tests_run; requested host-verified log ({test_issues[0][:140]})",
                        )
                        return (
                            _save_council(
                                council["id"],
                                mediatorCursor=cur,
                                pendingMembers={**pending_meta, "_merge_gate_repaired": True, "_mediator_reply_fp": rfp},
                                events=events,
                            )
                            or council
                        ), bus_events
                if hard_fail:
                    err_msg = "; ".join(test_issues)
                    failed_council = _save_council(council["id"], lastError=err_msg[:240]) or council
                    return _finalize_council_merge(
                        failed_council,
                        {**enriched_result, "status": "FAILED", "gateErrors": test_issues},
                        mediator_cursor=new_cursor,
                        event_note=f"Final merge failed host test verification: {err_msg[:160]}",
                    )
                # Honest downgrade when no host log could be verified even after retry
                enriched_result["status"] = "COMPLETED_UNVERIFIED"
                enriched_result["verificationStatus"] = "unverified"
                enriched_result["unverified_reason"] = "; ".join(test_issues)[:400]
            else:
                enriched_result["verificationStatus"] = "verified"

        return _dispatch_author_merge_audit(council, enriched_result, new_cursor)

    return council, bus_events


def _process_member_reply(council: dict[str, Any], member_id: str, reply: str, new_cursor: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Process one member's reply during debating_stances, challenging, consulting, or verifying_merge."""
    state = council["state"]
    bus_events: list[dict[str, Any]] = []
    pending = dict(council.get("pendingMembers") or {})
    p_info = pending.get(member_id)
    if not isinstance(p_info, dict):
        return council, bus_events

    member_meta = next((m for m in (council.get("members") or []) if m.get("memberId") == member_id), {})
    events = list(council["events"])
    old_hash = str(p_info.get("statusHash") or "")
    _, cur_hash = _git_status_fingerprint(str(member_meta.get("cwd") or ""))
    dirty_warn = ""
    if old_hash and cur_hash and cur_hash != old_hash:
        dirty_warn = f"WARNING: Read-only member {member_id} modified its worktree during {state}!"
        events = _append_event(events, "readonly_violation", dirty_warn)

    if state == "verifying_merge":
        old_med_hash = str(p_info.get("medStatusHash") or "")
        med_cwd = str((council.get("mediator") or {}).get("cwd") or "")
        _, cur_med_hash = _git_status_fingerprint(med_cwd)
        if old_med_hash and cur_med_hash and cur_med_hash != old_med_hash and str(member_meta.get("cwd") or "") != med_cwd:
            events = _append_event(events, "readonly_violation", f"WARNING: {member_id} modified Mediator worktree during read-only audit!")

        parsed_audit = extract_tagged_json(reply, "MOSS_MERGE_AUDIT")
        if not parsed_audit:
            if not p_info.get("repaired"):
                ok, _, cur, rfp, _ = _send_to_session(member_meta, build_format_repair_prompt("MOSS_MERGE_AUDIT"))
                if ok:
                    pending[member_id] = {**p_info, "cursor": cur, "replyFp": rfp, "repaired": True}
                    events = _append_event(events, "format_retry", f"Requested {member_id} to re-emit <MOSS_MERGE_AUDIT>")
                    return (_save_council(council["id"], pendingMembers=pending, events=events) or council), bus_events
            parsed_audit = {
                "member_id": member_id,
                "verdict": "PASS",
                "breaches": [],
                "audit_note": "Unstructured reply after format retry",
            }

        pending.pop(member_id, None)
        mres = dict(council.get("mergeResult") or {})
        audits = dict(mres.get("authorAudits") or {})
        audits[member_id] = parsed_audit
        mres["authorAudits"] = audits
        a_verdict = str(parsed_audit.get("verdict") or "PASS").strip().upper()
        events = _append_event(events, "audit_received", f"Phase 3.5 audit: {member_id} -> {a_verdict}")
        updated = _save_council(council["id"], pendingMembers=pending, mergeResult=mres, events=events) or council
        if pending:
            return updated, bus_events

        breach_lines: list[str] = []
        for mid, aud in audits.items():
            if not isinstance(aud, dict):
                continue
            v = str(aud.get("verdict") or "PASS").strip().upper()
            raw_breaches = aud.get("breaches")
            b_list = raw_breaches if isinstance(raw_breaches, list) else []
            if v == "BREACH" or b_list:
                if b_list:
                    for b in b_list:
                        if isinstance(b, dict):
                            breach_lines.append(
                                f"- [{mid} | {b.get('cluster_id') or '?'}] "
                                f"{b.get('contract_item') or 'Contract breach'} @ {b.get('location') or 'n/a'}: "
                                f"{b.get('detail') or ''}"
                            )
                        elif str(b).strip():
                            breach_lines.append(f"- [{mid}] {b}")
                else:
                    breach_lines.append(f"- [{mid}] Reported BREACH without structured breach items")

        if breach_lines:
            events = _append_event(
                updated["events"],
                "audit_breach",
                f"Author audit found {len(breach_lines)} contract breach(es); dispatching 1-shot fix to Mediator",
            )
            updated = _save_council(updated["id"], events=events) or updated
            return _dispatch_final_merge(updated, audit_breaches="\n".join(breach_lines)), bus_events

        return _finalize_council_merge(
            updated,
            mres,
            event_note=f"Phase 3.5 author audit passed ({', '.join(audits.keys())}) -> finalized merge",
        )

    if state == "consulting":
        pending.pop(member_id, None)
        cstate = dict(council.get("clusterState") or {})
        replies = dict(cstate.get("_phase3_consult") or {})
        replies[member_id] = reply[:3000]
        cstate["_phase3_consult"] = replies
        events = _append_event(events, "consult_reply", f"Received post-merge consultation reply from {member_id}")
        updated = _save_council(council["id"], pendingMembers=pending, clusterState=cstate, events=events) or council
        if not pending:
            combined = "\n\n".join(f"### {mid}\n{txt}" for mid, txt in replies.items())
            return _dispatch_final_merge(updated, consultation_reply=combined), bus_events
        return updated, bus_events

    cid = council["activeClusterId"]
    cluster = _get_cluster(council, cid)
    if not cluster:
        return council, bus_events

    tag = "MOSS_MEMBER_STANCE" if state == "debating_stances" else "MOSS_MEMBER_CHALLENGE"
    parsed = extract_tagged_json(reply, tag)
    if not parsed:
        if not p_info.get("repaired"):
            ok, _, cur, rfp, _ = _send_to_session(member_meta, build_format_repair_prompt(tag))
            if ok:
                pending[member_id] = {**p_info, "cursor": cur, "replyFp": rfp, "repaired": True}
                events = _append_event(events, "format_retry", f"Requested {member_id} to re-emit <{tag}>")
                return (_save_council(council["id"], pendingMembers=pending, events=events) or council), bus_events
        if state == "debating_stances":
            parsed = {"cluster_id": cid, "member_id": member_id, "suggested_synthesis": reply[:1000], "raw": reply[:1500]}
        else:
            parsed = {"cluster_id": cid, "member_id": member_id, "round": council["currentRound"], "verdict": "OBJECT", "peer_rebuttals": [], "counterexamples": [{"target": "unstructured reply", "scenario": reply[:600], "impact": "manual review needed"}]}

    pending.pop(member_id, None)
    cstate = dict(council.get("clusterState") or {})
    st = dict(cstate.get(cid) or {})
    if dirty_warn:
        warns = list(st.get("dirtyWarnings") or [])
        warns.append(dirty_warn)
        st["dirtyWarnings"] = warns

    if state == "debating_stances":
        stances = dict(st.get("stances") or {})
        stances[member_id] = parsed
        st["stances"] = stances
        cstate[cid] = st
        events = _append_event(events, "stance_received", f"Cluster {cid}: received Round 1 stance from {member_id}")
        updated = _save_council(council["id"], pendingMembers=pending, clusterState=cstate, events=events) or council
        if not pending:
            return _dispatch_mediator_synthesis(updated, cluster, round_num=1), bus_events
        return updated, bus_events

    # state == "challenging"
    round_num = int(council.get("currentRound") or 1)
    ch_all = dict(st.get("challengesByRound") or {})
    ch_round = dict(ch_all.get(str(round_num)) or {})
    ch_round[member_id] = parsed
    ch_all[str(round_num)] = ch_round
    st["challengesByRound"] = ch_all
    cstate[cid] = st
    verdict = str(parsed.get("verdict") or "OBJECT").strip().upper()
    events = _append_event(events, "challenge_received", f"Cluster {cid} R{round_num}: {member_id} -> {verdict}")
    updated = _save_council(council["id"], pendingMembers=pending, clusterState=cstate, events=events) or council
    if pending:
        return updated, bus_events

    verdicts = {mid: str(ch.get("verdict") or "OBJECT").strip().upper() for mid, ch in ch_round.items()}
    proposals = st.get("proposals") or []
    latest_prop = proposals[-1] if proposals else {}

    # Collect any lightweight upstream_amendments reported during this challenge round
    round_amendments: list[dict[str, str]] = []
    for ch in ch_round.values():
        if isinstance(ch, dict):
            round_amendments.extend(_normalize_upstream_amendments(ch.get("upstream_amendments")))

    # 1. Unanimous AGREE -> lock immediately into Contract Card without extra Mediator turn!
    if verdicts and all(v == "AGREE" for v in verdicts.values()):
        dec = str(
            ((latest_prop.get("contract_card") or {}).get("summary") if isinstance(latest_prop.get("contract_card"), dict) else "")
            or latest_prop.get("final_decision")
            or latest_prop.get("proposal_summary")
            or ""
        ).strip()
        return _lock_cluster_and_advance(
            updated,
            cluster,
            decision_text=dec,
            decided_by="consensus",
            proposal=latest_prop,
            upstream_amendments=round_amendments,
        ), bus_events

    # 2. Legacy REOPEN_UPSTREAM compatibility -> convert cleanly to guidance note without rolling back
    reopen_reqs = [
        f"{mid} flagged upstream gap on {ch.get('reopen_target')}"
        for mid, ch in ch_round.items()
        if str(ch.get("verdict") or "").strip().upper() == "REOPEN_UPSTREAM" and ch.get("reopen_target")
    ]
    if reopen_reqs and int(updated.get("reopenCount") or 0) < _MAX_REOPENS:
        updated = _save_council(updated["id"], reopenCount=int(updated.get("reopenCount") or 0) + 1) or updated
        return _dispatch_mediator_synthesis(
            updated,
            cluster,
            round_num=round_num + 1,
            latest_challenges=ch_round,
            reopen_note="; ".join(reopen_reqs),
        ), bus_events

    # 3. Objections or patches -> send back to Mediator for next synthesis / lock_ready / deadlock
    next_round = round_num + 1
    return _dispatch_mediator_synthesis(updated, cluster, round_num=next_round, latest_challenges=ch_round), bus_events
