"""Prompt builders and the formatting helpers they use."""

from __future__ import annotations

import json
import os
import re
import tempfile
from typing import Any

from .store import (
    _MAX_CLUSTER_DIFF_CHARS,
    _MAX_CONTRACT_SUMMARY_CHARS,
    _MAX_PER_MEMBER_PAYLOAD_CHARS,
    _git_run,
)


# ---------------------------------------------------------------------------
# English Prompt Builders (audited for flow alignment, precision & generality)
# ---------------------------------------------------------------------------

def _council_evidence_dir(council_id: str, create: bool = True) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(council_id or "council")).strip("_") or "council"
    path = os.path.join(tempfile.gettempdir(), f"moss_council_{safe}")
    if create:
        os.makedirs(path, exist_ok=True)
    return path


def _compact_one_line(text: Any, max_chars: int = _MAX_CONTRACT_SUMMARY_CHARS) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if max_chars > 0 and len(clean) > max_chars:
        return clean[: max_chars - 3].rstrip() + "..."
    return clean


def _normalize_upstream_amendments(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        target = str(item.get("target_cluster") or item.get("targetCluster") or "").strip()
        gap = _compact_one_line(item.get("gap") or "", 240)
        adj = _compact_one_line(item.get("adjustment") or "", 280)
        if not target or (not gap and not adj):
            continue
        if gap.lower().startswith("optional:"):
            continue
        out.append({"target_cluster": target, "gap": gap, "adjustment": adj})
    return out


def _normalize_file_actions(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, dict):
            f = str(item.get("file") or "").strip()
            act = _compact_one_line(item.get("action") or "", 260)
            if f and act:
                out.append({"file": f, "action": act})
        elif isinstance(item, str) and item.strip():
            out.append({"file": "*", "action": _compact_one_line(item, 260)})
    return out[:25]


def _normalize_dropped(raw: Any) -> dict[str, list[str]]:
    if isinstance(raw, dict):
        out: dict[str, list[str]] = {}
        for k, vals in raw.items():
            key = str(k).strip()
            if not key:
                continue
            if isinstance(vals, list):
                cleaned = [_compact_one_line(v, 220) for v in vals if str(v or "").strip()]
            elif str(vals or "").strip():
                cleaned = [_compact_one_line(vals, 220)]
            else:
                cleaned = []
            if cleaned:
                out[key] = cleaned[:12]
        return out
    if isinstance(raw, list):
        cleaned = [_compact_one_line(v, 220) for v in raw if str(v or "").strip()]
        return {"all": cleaned[:12]} if cleaned else {}
    return {}


def _format_ledger(ledger: list[dict[str, Any]]) -> str:
    """Render locked clusters as compact, scannable Contract Cards (never sprawling legalistic prose)."""
    if not ledger:
        return "(None yet — this is the first cluster.)"
    lines: list[str] = []
    for item in ledger:
        cid = item.get("clusterId") or "?"
        title = item.get("title") or ""
        decided_by = item.get("decidedBy") or "consensus"
        summary = _compact_one_line(item.get("summary") or item.get("decision") or "", _MAX_CONTRACT_SUMMARY_CHARS)
        file_actions = item.get("fileActions") or []
        invariants = item.get("invariants") or item.get("couplingConstraints") or []
        dropped = item.get("dropped") or {}
        tradeoffs = item.get("tradeoffs") or []
        amendments = item.get("upstreamAmendments") or []
        dissent = item.get("dissent") or []

        lines.append(f"- [{cid}] {title} (decided_by={decided_by}): {summary}")
        for fa in file_actions:
            if isinstance(fa, dict) and fa.get("file") and fa.get("action"):
                lines.append(f"    file_action [{fa['file']}]: {fa['action']}")
        for inv in invariants:
            lines.append(f"    invariant: {_compact_one_line(inv, 240)}")
        if isinstance(dropped, dict):
            for mid, d_items in dropped.items():
                for d_it in (d_items or []):
                    lines.append(f"    dropped[{mid}]: {_compact_one_line(d_it, 220)}")
        elif isinstance(dropped, list):
            for d_it in dropped:
                lines.append(f"    dropped: {_compact_one_line(d_it, 220)}")
        for t in tradeoffs:
            lines.append(f"    tradeoff: {_compact_one_line(t, 220)}")
        for am in amendments:
            if isinstance(am, dict) and am.get("target_cluster"):
                lines.append(
                    f"    amends [{am['target_cluster']}]: {am.get('gap') or ''} => {am.get('adjustment') or ''}".rstrip()
                )
        for d in dissent:
            note = d.get("note") if isinstance(d, dict) else str(d)
            if note:
                lines.append(f"    dissent: {_compact_one_line(note, 220)}")
    return "\n".join(lines)


def _spill_member_payload(council_id: str, label: str, member_id: str, serialized: str) -> str:
    """Persist an oversized single-member JSON payload to disk so nothing is ever silently lost."""
    from pathlib import Path

    base_dir = Path(os.environ.get("MOSS_ORCHESTRATOR_DB") or "persist/orchestrator.sqlite3").resolve().parent / "council_payloads"
    base_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-zA-Z0-9_.-]+", "_", f"{council_id}_{label}_{member_id}.json")
    path = base_dir / safe
    path.write_text(serialized, encoding="utf-8")
    return str(path)


def _format_member_payload_map(
    payloads: dict[str, Any],
    *,
    council_id: str,
    label: str,
    max_per_member: int = _MAX_PER_MEMBER_PAYLOAD_CHARS,
) -> str:
    """Format each member's structured JSON fairly with NO cross-member global cutoff."""
    if not payloads:
        return "(None)"
    blocks: list[str] = []
    for mid, data in payloads.items():
        serialized = json.dumps(data, ensure_ascii=False, indent=2)
        if len(serialized) <= max_per_member:
            blocks.append(f"### {mid}\n{serialized}")
        else:
            spill_path = _spill_member_payload(council_id, label, str(mid), serialized)
            blocks.append(
                f"### {mid} (full JSON saved to {spill_path} — {len(serialized)} chars; showing first {max_per_member} chars)\n"
                + serialized[:max_per_member]
                + f"\n... [READ FULL JSON AT: {spill_path}]"
            )
    return "\n\n".join(blocks)


def _collect_cluster_files_diff(cwd: str, base_sha: str, files: list[str], max_chars: int = _MAX_CLUSTER_DIFF_CHARS) -> str:
    """Collect read-only git diff strictly scoped to `files` for a member's worktree."""
    if not cwd or not os.path.isdir(cwd) or not files:
        return ""
    clean_files = [str(f).strip() for f in files if str(f).strip()][:40]
    if not clean_files:
        return ""
    ref = (base_sha or "").strip() or "HEAD"
    rc, diff_out, _ = _git_run(cwd, ["diff", "--no-color", ref, "--", *clean_files], timeout=8.0)
    parts: list[str] = []
    if rc == 0 and diff_out.strip():
        parts.append(diff_out.strip())
    rc_u, u_out, _ = _git_run(cwd, ["ls-files", "--others", "--exclude-standard", "--", *clean_files], timeout=4.0)
    if rc_u == 0 and u_out.strip():
        for rel in [ln.strip() for ln in u_out.splitlines() if ln.strip()][:10]:
            full_path = os.path.join(cwd, rel)
            if os.path.isfile(full_path):
                try:
                    with open(full_path, encoding="utf-8", errors="replace") as fh:
                        snippet = fh.read(3000)
                    parts.append(f"--- /dev/null\n+++ b/{rel} [untracked file preview]\n{snippet}")
                except OSError:
                    parts.append(f"[Untracked file: {rel}]")
    combined = "\n\n".join(parts).strip()
    if not combined:
        return ""
    if len(combined) > max_chars:
        combined = combined[:max_chars] + f"\n... [cluster diff truncated at {max_chars} chars; inspect full files read-only under {cwd}]"
    return combined


def _format_member_diffs_for_files(
    member_diffs: dict[str, dict[str, Any]],
    member_ids: list[str],
    exclude_member: str = "",
    max_per_member: int = 12000,
    cluster_files: list[str] | None = None,
    base_sha: str = "",
) -> str:
    blocks = []
    for mid in member_ids:
        if mid == exclude_member:
            continue
        d = member_diffs.get(mid)
        if not d:
            continue
        cwd = str(d.get("cwd") or "")
        header = f"### {mid} ({d.get('displayName') or mid} | harness={d.get('harness')} | role={d.get('role')} | branch={d.get('branch') or 'n/a'} | cwd={cwd or 'n/a'})"
        if d.get("role") == "advisor" and not d.get("diff"):
            blocks.append(header + "\n(Read-only advisor — no independent code diff.)")
            continue
        diff_body = ""
        if cluster_files and cwd:
            diff_body = _collect_cluster_files_diff(cwd, base_sha, cluster_files, max_chars=max_per_member)
            if not diff_body:
                diff_body = f"(No direct git diff on {', '.join(cluster_files[:12])} in {cwd}; inspect worktree read-only if needed.)"
        else:
            diff_body = d.get("diff") or "(no diff captured)"
            if len(diff_body) > max_per_member:
                diff_body = diff_body[:max_per_member] + f"\n... [truncated at {max_per_member} chars; inspect full worktree at {cwd}]"
        stat = "" if cluster_files else (d.get("stat") or "")
        dirty_note = " [includes uncommitted working-tree edits]" if d.get("dirty") else ""
        files_line = "" if cluster_files else f"Files: {', '.join(d.get('files') or [])}\n"
        blocks.append(f"{header}{dirty_note}\n{files_line}{stat}\n\n{diff_body}".strip())
    return "\n\n".join(blocks) if blocks else "(No other participant diffs.)"


def _member_meta_map(council: dict[str, Any]) -> dict[str, dict[str, Any]]:
    ctx_diffs = (council.get("context") or {}).get("memberDiffs") or {}
    out: dict[str, dict[str, Any]] = {}
    for m in (council.get("members") or []):
        mid = str(m.get("memberId") or "")
        if not mid:
            continue
        d = ctx_diffs.get(mid) or {}
        out[mid] = {
            "memberId": mid,
            "displayName": d.get("displayName") or m.get("displayName") or mid,
            "harness": d.get("harness") or m.get("harness") or "",
            "role": d.get("role") or m.get("role") or "author",
            "branch": d.get("branch") or m.get("gitBranch") or "",
            "head": d.get("head") or m.get("gitHead") or "",
            "dirty": bool(d.get("dirty") if "dirty" in d else m.get("gitDirty")),
            "cwd": str(d.get("cwd") or m.get("cwd") or ""),
        }
    for mid, d in ctx_diffs.items():
        if mid not in out and isinstance(d, dict):
            out[mid] = {
                "memberId": mid,
                "displayName": d.get("displayName") or mid,
                "harness": d.get("harness") or "",
                "role": d.get("role") or "author",
                "branch": d.get("branch") or "",
                "head": d.get("head") or "",
                "dirty": bool(d.get("dirty")),
                "cwd": str(d.get("cwd") or ""),
            }
    return out


def _format_peer_worktrees(council: dict[str, Any], member_ids: list[str], exclude_member: str = "") -> str:
    meta_by_id = _member_meta_map(council)
    lines: list[str] = []
    for mid in member_ids:
        if mid == exclude_member:
            continue
        info = meta_by_id.get(mid)
        if not info:
            continue
        dirty_tag = ", includes uncommitted edits" if info.get("dirty") else ""
        lines.append(
            f"- {mid} ({info['displayName']} | harness={info['harness'] or 'n/a'} | role={info['role']} | "
            f"branch={info['branch'] or 'n/a'} | head={info['head'] or 'n/a'}{dirty_tag} | cwd={info['cwd'] or 'n/a'})"
        )
    return "\n".join(lines) if lines else "(No other involved participants.)"


def _pick_peer_example_id(involved: list[str], self_id: str) -> str:
    for mid in involved:
        if mid and mid != self_id:
            return str(mid)
    return "M1" if self_id == "M2" else "M2"


def build_phase1_plan_prompt(council: dict[str, Any]) -> str:
    ctx = council.get("context") or {}
    member_diffs = ctx.get("memberDiffs") or {}
    all_ids = [m["memberId"] for m in (council.get("members") or [])] or list(member_diffs.keys())
    participants_text = _format_member_diffs_for_files(member_diffs, all_ids, max_per_member=12000)
    overlap = ctx.get("overlapFiles") or {}
    overlap_text = "\n".join(f"- {f}: {', '.join(mids)}" for f, mids in sorted(overlap.items())) or "(No identical file overlaps; inspect carefully for semantic/contract conflicts across files.)"
    merge_tree = ctx.get("mergeTreeConflicts") or "(Not applicable or clean textual merge on committed HEADs.)"
    base_sha = ctx.get("baseSha") or "unknown"
    instructions = (council.get("instructions") or "").strip() or "(None)"

    return (
        "You are the Mediator coordinating a multi-agent merge across multiple participants "
        "(worktree authors and/or read-only advisors) and executing the final merged implementation.\n\n"
        "IMPORTANT: Do NOT edit any files or pick a winner yet. Your task in Phase 1 is to analyze "
        f"all participants' changes relative to their common merge-base ({base_sha}), identify both "
        "explicit git conflicts AND implicit semantic/contract conflicts, group tightly coupled "
        "details into unified Discussion Clusters, and order those clusters topologically by dependency.\n\n"
        f"[Common Merge-Base]\n{base_sha}\n\n"
        f"[Participants & Changes]\n{participants_text}\n\n"
        f"[Overlapping Files Touched By >= 2 Participants]\n{overlap_text}\n\n"
        f"[Read-Only git merge-tree Conflict Preview]\n{merge_tree}\n\n"
        f"[User Instructions]\n{instructions}\n\n"
        "[Clustering Rules]\n"
        "1. Keep strongly coupled details inside the SAME cluster (e.g., a schema/interface change and "
        "the validation/retry logic built on it must be debated together, never split apart).\n"
        "2. Order clusters topologically via `depends_on`: upstream architectural/contract decisions first, "
        "downstream implementation details later.\n"
        "3. Capture implicit semantic conflicts (changes in different files/lines with incompatible "
        "assumptions about shared state, data contracts, or invariants).\n"
        "4. Put purely mechanical, zero-design-conflict changes in `auto_mergeable`. EVERY file listed in "
        "`[Overlapping Files Touched By >= 2 Participants]` MUST appear in at least one cluster's `files` "
        "or in `auto_mergeable` (omitting overlapping files will fail automated validation). If ALL changes "
        "are purely mechanical with zero design divergences, `clusters` may be `[]`.\n"
        "5. Include only participants relevant to a cluster in `involved_members` (use exact IDs "
        f"from: {', '.join(all_ids)}). Write sharp, concrete opening questions per involved member pointing "
        "to exact files, symbols, and behavioral differences. For `role=advisor` participants, frame questions "
        "around architectural/caller-impact review rather than their own code diff.\n"
        "6. FORWARDING RULE: Only the JSON inside the final XML tags is parsed and forwarded downstream. "
        "Keep all concrete file paths, symbols, coupling reasons, and questions self-contained inside the JSON, "
        "keep prose outside minimal, and do NOT write the XML tag name anywhere in prose before the final block.\n"
        "7. Output strictly valid JSON inside the XML tags (no comments, no trailing commas). Keys must strictly "
        "follow the English schema; string values may concisely use the project's working language (English or Chinese).\n\n"
        "End your response with:\n"
        "<MOSS_COUNCIL_PLAN>\n"
        "{\n"
        '  "auto_mergeable": [\n'
        '    {"files": ["path/a.py"], "reason": "Why no design debate is needed"}\n'
        "  ],\n"
        '  "clusters": [\n'
        "    {\n"
        '      "id": "C1",\n'
        '      "title": "Short descriptive title",\n'
        '      "depends_on": [],\n'
        '      "involved_members": ["M1", "M2"],\n'
        '      "files": ["path/to/file.py"],\n'
        '      "why_coupled": "Explain why the details in this cluster must be decided together",\n'
        '      "divergences_summary": "Neutral comparison of each participant approach without prejudging",\n'
        '      "questions_by_member": {\n'
        '        "M1": ["Concrete question 1"],\n'
        '        "M2": ["Concrete question 1"]\n'
        "      }\n"
        "    }\n"
        "  ]\n"
        "}\n"
        "</MOSS_COUNCIL_PLAN>"
    )


def build_plan_coverage_repair_prompt(missing_files: list[str]) -> str:
    joined = ", ".join(missing_files)
    return (
        "Automated Phase 1 coverage check FAILED: your `<MOSS_COUNCIL_PLAN>` omitted the following "
        f"multi-participant overlapping file(s): {joined}.\n"
        "Every overlapping file MUST be explicitly assigned to an existing/new cluster's `files` OR to "
        "`auto_mergeable` (if purely mechanical). Re-emit the complete, strictly valid `<MOSS_COUNCIL_PLAN>` JSON."
    )


def build_round1_stance_prompt(council: dict[str, Any], cluster: dict[str, Any], member_id: str) -> str:
    ctx = council.get("context") or {}
    meta_by_id = _member_meta_map(council)
    my_meta = meta_by_id.get(member_id) or {"role": "author", "branch": "", "cwd": ""}
    is_advisor = str(my_meta.get("role") or "author") == "advisor"
    involved = list(cluster.get("involved_members") or []) or list(meta_by_id.keys())
    peer_example_id = _pick_peer_example_id(involved, member_id)
    base_sha = str(ctx.get("baseShaFull") or ctx.get("baseSha") or "HEAD")
    base_short = str(ctx.get("baseSha") or base_sha[:12] or "HEAD")
    peer_worktrees = _format_peer_worktrees(council, involved, exclude_member=member_id)

    questions = (cluster.get("questions_by_member") or {}).get(member_id) or [
        "Explain the key invariants, failure modes, and coupling constraints for this cluster."
    ]
    q_text = "\n".join(f"- {q}" for q in questions)
    locked = _format_ledger(council.get("ledger") or [])
    auto_items = (council.get("plan") or {}).get("auto_mergeable") or []
    auto_text = (
        "\n".join(
            f"- {', '.join(it.get('files') or [])}: {it.get('reason') or 'mechanical'}"
            for it in auto_items
            if isinstance(it, dict) and it.get("files")
        )
        or "(None)"
    )
    all_clusters = (council.get("plan") or {}).get("clusters") or []
    cstate = council.get("clusterState") or {}
    upcoming = [
        f"- {c.get('id')}: {c.get('title')} (files={', '.join((c.get('files') or [])[:6])}; depends_on={c.get('depends_on') or []})"
        for c in all_clusters
        if c.get("id") != cluster.get("id") and (cstate.get(c.get("id")) or {}).get("status") != "locked"
    ]
    upcoming_text = "\n".join(upcoming) if upcoming else "(None)"

    if is_advisor:
        role_intro = (
            f'You are participating as Read-Only Advisor Member "{member_id}" (no independent code diff) '
            "in a multi-agent merge discussion led by the Mediator. Evaluate the authors' designs from a "
            "global architectural, caller-contract, and edge-case perspective."
        )
        self_perspective = "global invariants and caller contracts"
        role_rules = (
            "1. Architectural & Caller Invariants: What cross-cutting invariants or caller contracts must the merged solution preserve?\n"
            "2. Hidden Failure Modes: What edge cases or regressions across the authors' implementations could break production or tests?\n"
        )
    else:
        role_intro = (
            f'You are participating as Author Member "{member_id}" (branch={my_meta.get("branch") or "n/a"}, '
            f'cwd={my_meta.get("cwd") or "n/a"}) in a multi-agent merge discussion led by the Mediator.'
        )
        self_perspective = "your design and invariants"
        role_rules = (
            "1. Design Intent & Invariants: What exact invariants or guarantees does your approach protect (cite exact file/symbol)?\n"
            "2. Pitfalls Avoided: What specific bugs or failure modes did you hit or guard against?\n"
        )

    return (
        "[STRICT READ-ONLY ADVISORY MODE]\n"
        f"{role_intro}\n"
        "You MUST NOT edit any files, write to disk, run mutating commands, or alter git state. "
        "Use read-only inspection and your existing session context only.\n\n"
        f"[Common Merge-Base]\n{base_short} (full: {base_sha})\n\n"
        f"[Locked Decision Contract Cards (upstream decisions already settled)]\n{locked}\n\n"
        f"[Auto-Mergeable Files Proposed By Mediator (flag in `scope_warnings` if any actually have semantic conflicts)]\n{auto_text}\n\n"
        f"[Active Discussion Cluster: {cluster.get('id')} — {cluster.get('title')}]\n"
        f"- Starting file pointers: {', '.join(cluster.get('files') or [])}\n"
        f"- Why these details are coupled: {cluster.get('why_coupled') or 'Related design details'}\n"
        f"- Neutral divergence summary: {cluster.get('divergences_summary') or ''}\n\n"
        f"[Upcoming Unsettled Clusters (flag cross-cluster impacts early)]\n{upcoming_text}\n\n"
        f"[Other Involved Participants' Worktrees (READ-ONLY — inspect directly)]\n{peer_worktrees}\n"
        f"Inspect peer worktrees directly using read-only file reads or `git -C <peer_cwd> diff {base_sha}` "
        f"to see for yourself where their actual code conflicts with or complements {self_perspective}, "
        "including coupled files outside the starting pointers.\n\n"
        f"[Mediator's Questions For You ({member_id})]\n{q_text}\n\n"
        "[Instructions]\n"
        f"{role_rules}"
        "3. Coupling & Scope Warnings / Upstream Callbacks: If another approach is adopted here, what coupled details "
        "break? If any file in `auto_mergeable` actually requires design debate, note it in `scope_warnings`. "
        "If inspecting this cluster exposes an oversight in an already-locked upstream cluster, record it in "
        "`upstream_amendments` so the Mediator reconciles it without restarting debate.\n"
        "4. Peer Assessment: Based on your direct read-only inspection of peers' real code, state concrete strengths "
        "AND exact failure scenarios where their code breaks.\n"
        "5. No false compromise: Do NOT suggest bolting multiple implementations together behind a toggle unless "
        "genuinely necessary; propose a clean unified design boundary.\n"
        "6. FORWARDING RULE: Only the JSON inside the final XML tags is forwarded to the Mediator and peers — prose "
        "outside the tags is NOT forwarded. Put ALL concrete file paths, symbol names, invariants, and failure scenarios "
        "self-contained inside the JSON, keep prose outside minimal, and do NOT write the XML tag name in prose before the final block.\n"
        "7. Output strictly valid JSON (no comments, no trailing commas). Keys must follow the English schema; "
        "string values may concisely use the project's working language (English or Chinese).\n\n"
        "End your response with:\n"
        "<MOSS_MEMBER_STANCE>\n"
        "{\n"
        f'  "cluster_id": "{cluster.get("id")}",\n'
        f'  "member_id": "{member_id}",\n'
        '  "invariants": ["Must-hold invariant 1 (cite exact file/symbol)"],\n'
        '  "pitfalls_avoided": ["Concrete bug/edge case prevented 1"],\n'
        '  "coupling_notes": ["Impact on coupled details or upcoming clusters"],\n'
        '  "scope_warnings": [],\n'
        f'  "strengths_in_others": [{{"member": "{peer_example_id}", "point": "..."}}],\n'
        '  "concerns_in_others": [\n'
        f'    {{"member": "{peer_example_id}", "point": "...", "failure_scenario": "Exact code path / runtime condition under which it breaks"}}\n'
        "  ],\n"
        '  "upstream_amendments": [],\n'
        '  "suggested_synthesis": "Concise concrete unified design boundary"\n'
        "}\n"
        "</MOSS_MEMBER_STANCE>"
    )


def build_synthesis_prompt(
    council: dict[str, Any],
    cluster: dict[str, Any],
    round_num: int,
    stances: dict[str, Any],
    latest_challenges: dict[str, Any] | None = None,
    reopen_note: str = "",
) -> str:
    max_rounds = int(council.get("maxRounds") or 3)
    council_id = str(council.get("id") or "council")
    cid = str(cluster.get("id") or "C")
    involved = list(cluster.get("involved_members") or []) or list(stances.keys()) or ["M1", "M2"]
    locked = _format_ledger(council.get("ledger") or [])
    if round_num <= 1 or not latest_challenges:
        stances_block = _format_member_payload_map(
            stances,
            council_id=council_id,
            label=f"{cid}_stances",
        )
        stances_section = f"[Round 1 Member Stances]\n{stances_block}\n"
    else:
        member_keys = ", ".join(stances.keys()) if stances else "none"
        stances_section = (
            f"[Round 1 Member Stances]\n"
            f"(Full Round 1 stances for {member_keys} were already delivered in Round 1 above; "
            f"refer back to them alongside the new challenges below.)\n"
        )
    challenges_section = ""
    if latest_challenges:
        ch_block = _format_member_payload_map(
            latest_challenges,
            council_id=council_id,
            label=f"{cid}_r{round_num - 1}_challenges",
        )
        challenges_section = (
            f"\n[Latest Cross-Debate Challenges (from Round {round_num - 1})]\n"
            f"{ch_block}\n"
        )
    reopen_section = f"\n[Additional Context / Guidance]\n{reopen_note}\n" if reopen_note else ""
    round_rule_note = ""
    if round_num <= 1 and max_rounds > 1:
        round_rule_note = (
            "\nIMPORTANT (ROUND 1 MANDATORY VERIFICATION): Do NOT emit `LOCK_READY` in Round 1. "
            "Always emit `PROPOSE` so every involved participant reviews your exact `contract_card` "
            "and `dropped_from` list alongside peers' raw statements before the cluster is locked.\n"
        )
    elif round_num >= max_rounds:
        round_rule_note = (
            "\nIMPORTANT (FINAL ROUND): This is the final round for this cluster. "
            "Set `status` to `\"LOCK_READY\"` if all objections have been resolved or trivially patched, "
            "or `\"DEADLOCK\"` if mutually exclusive tradeoffs remain unresolved (and provide crisp "
            "`deadlock_options` + `mediator_recommendation`).\n"
        )

    sample_map = ", ".join(f'"{m}": ["..."]' for m in involved[:4])
    sample_relay = ",\n".join(f'    "{m}": "Sharpest unresolved tension or verification focus for {m}"' for m in involved[:4])
    sample_qs = ",\n".join(f'    "{m}": "Specific falsification or verification question for {m}"' for m in involved[:4])

    return (
        f"You are the Mediator for Cluster {cid} — {cluster.get('title')} "
        f"(Round {round_num} of {max_rounds}).\n"
        "Do NOT edit any files yet.\n\n"
        f"[Locked Decision Contract Cards]\n{locked}\n\n"
        f"[Cluster Summary]\n"
        f"- Involved members: {', '.join(involved)}\n"
        f"- Files: {', '.join(cluster.get('files') or [])}\n"
        f"- Coupling: {cluster.get('why_coupled') or ''}\n"
        f"{reopen_section}\n"
        f"{stances_section}"
        f"{challenges_section}"
        f"{round_rule_note}\n"
        "[Synthesis & Anti-Bias Rules]\n"
        "1. Synthesize ONE clean, coherent design (`proposal_summary`) satisfying verified invariants. "
        "Do NOT stitch redundant mechanisms together out of politeness, and do NOT favor a branch merely because it shares your working directory.\n"
        "2. EXPLICIT DROPPED LIST (`dropped_from`): For EVERY involved member, explicitly list which concrete mechanisms, "
        "branches, or checks from their code are NOT adopted and why they are safe to drop (use `[]` only if zero logic from that member is dropped). "
        "Never silently omit a participant's edge-case guard.\n"
        "3. COMPACT CONTRACT CARD (`contract_card` — NO LEGALISTIC PROSE): Write a crisp, checkable engineering specification instead of long essays:\n"
        "   - `summary`: <= 300 chars stating the core structural decision (which implementation forms the spine and how pieces connect).\n"
        "   - `file_actions`: exact per-file symbol-level actions (`keep X / drop Y / change signature Z`).\n"
        "   - `invariants`: 2-5 single-sentence testable assertions (`input/condition -> required behavior`).\n"
        "4. If any participant reported valid `upstream_amendments` for an earlier locked cluster or `scope_warnings` on `auto_mergeable`, "
        "fold accepted adjustments into `upstream_amendments` / `contract_card.file_actions` so Phase 3 stays 100% consistent.\n"
        "5. Choose `status` accurately:\n"
        '   - "PROPOSE": send this proposal + `dropped_from` + `contract_card` to involved members for cross-debate (MANDATORY in Round 1 when max_rounds > 1).\n'
        '   - "LOCK_READY": ONLY in Round 2+ (or when max_rounds == 1) after all `OBJECT` verdicts are resolved and bounded patches are folded into `contract_card`.\n'
        '   - "DEADLOCK": when participants hold verified, mutually exclusive tradeoffs. Populate `deadlock_options` (2-3 concrete options) and `mediator_recommendation`.\n'
        "6. FORWARDING RULE: Only the JSON inside `<MOSS_COUNCIL_PROPOSAL>` is forwarded and recorded. Keep all specifics inside the JSON, "
        "keep prose outside minimal, and do NOT write `<MOSS_COUNCIL_PROPOSAL>` in prose before the final block.\n"
        "7. Output strictly valid JSON (no comments, no trailing commas). Keys must follow the English schema; string values may concisely use English or Chinese.\n\n"
        "End your response with:\n"
        "<MOSS_COUNCIL_PROPOSAL>\n"
        "{\n"
        f'  "cluster_id": "{cid}",\n'
        f'  "round": {round_num},\n'
        '  "status": "PROPOSE",\n'
        '  "proposal_summary": "Concrete unified design (interfaces, state transitions, exact files/symbols)",\n'
        f'  "adopted_from": {{{sample_map}}},\n'
        f'  "dropped_from": {{{sample_map}}},\n'
        '  "contract_card": {\n'
        '    "summary": "<= 300 chars concise structural decision (no legalistic filler)",\n'
        '    "file_actions": [\n'
        '      {"file": "path/to/file.py", "action": "Exact symbol-level keep/drop/modify action"}\n'
        "    ],\n"
        '    "invariants": [\n'
        '      "Single-sentence testable invariant 1"\n'
        "    ]\n"
        "  },\n"
        '  "tradeoffs": ["Explicit tradeoff and technical reason"],\n'
        '  "upstream_amendments": [],\n'
        '  "peer_arguments_relay": {\n'
        f"{sample_relay}\n"
        "  },\n"
        '  "targeted_questions": {\n'
        f"{sample_qs}\n"
        "  },\n"
        '  "deadlock_options": [\n'
        '    {"id": "opt1", "title": "...", "favors": "M1", "pros": "...", "cons": "..."},\n'
        '    {"id": "opt2", "title": "...", "favors": "M2", "pros": "...", "cons": "..."}\n'
        "  ],\n"
        '  "mediator_recommendation": "Recommended option ID and concise technical justification (required if DEADLOCK)"\n'
        "}\n"
        "</MOSS_COUNCIL_PROPOSAL>"
    )


def build_challenge_prompt(
    council: dict[str, Any],
    cluster: dict[str, Any],
    member_id: str,
    round_num: int,
    proposal: dict[str, Any],
) -> str:
    max_rounds = int(council.get("maxRounds") or 3)
    council_id = str(council.get("id") or "council")
    cid = str(cluster.get("id") or "C")
    meta_by_id = _member_meta_map(council)
    my_meta = meta_by_id.get(member_id) or {"role": "author"}
    is_advisor = str(my_meta.get("role") or "author") == "advisor"
    involved = list(cluster.get("involved_members") or []) or list(meta_by_id.keys())
    peer_example_id = _pick_peer_example_id(involved, member_id)
    peer_worktrees = _format_peer_worktrees(council, involved, exclude_member=member_id)

    cstate = (council.get("clusterState") or {}).get(cid) or {}
    if round_num <= 1:
        raw_source = {k: v for k, v in (cstate.get("stances") or {}).items() if k != member_id}
        raw_label = f"{cid}_r1_peer_stances_for_{member_id}"
    else:
        prev_ch = (cstate.get("challengesByRound") or {}).get(str(round_num - 1)) or {}
        if not prev_ch:
            prev_ch = cstate.get("stances") or {}
        raw_source = {k: v for k, v in prev_ch.items() if k != member_id}
        raw_label = f"{cid}_r{round_num}_peer_challenges_for_{member_id}"
    raw_peers_block = _format_member_payload_map(raw_source, council_id=council_id, label=raw_label)

    locked = _format_ledger(council.get("ledger") or [])
    peer_relay = (proposal.get("peer_arguments_relay") or {}).get(member_id) or "(Inspect peers' raw statements and the Mediator's proposal below.)"
    targeted_q = (proposal.get("targeted_questions") or {}).get(member_id) or "Does this Contract Card preserve every required invariant without introducing regressions?"
    prop_view = json.dumps(
        {
            "proposal_summary": proposal.get("proposal_summary"),
            "adopted_from": proposal.get("adopted_from"),
            "dropped_from": proposal.get("dropped_from"),
            "contract_card": proposal.get("contract_card") or {
                "summary": proposal.get("final_decision") or proposal.get("proposal_summary"),
                "invariants": proposal.get("coupling_constraints") or [],
            },
            "tradeoffs": proposal.get("tradeoffs"),
            "upstream_amendments": proposal.get("upstream_amendments") or [],
        },
        ensure_ascii=False,
        indent=2,
    )
    final_rule = ""
    if round_num >= max_rounds:
        final_rule = (
            "5. FINAL-ROUND FALSIFICATION RULE: This is the final debate round. If you OBJECT, cite the exact "
            "verifiable code path or runtime failure condition; if the disagreement is an irreducible priority "
            "tradeoff rather than a bug, state that clearly in `counterexamples` for tie-breaking.\n"
        )
    role_word = "Read-Only Advisor Member" if is_advisor else "Author Member"

    return (
        "[STRICT READ-ONLY ADVISORY MODE]\n"
        f'You are {role_word} "{member_id}" in Round {round_num} of {max_rounds} for Cluster {cid} ({cluster.get("title")}).\n'
        "You MUST NOT edit any files, write to disk, or run mutating commands.\n\n"
        f"[Locked Decision Contract Cards]\n{locked}\n\n"
        f"[Other Participants' Worktrees (READ-ONLY — inspect directly to verify any claim)]\n{peer_worktrees}\n\n"
        f"[Peers' Raw Statements & Counterexamples (direct from peers, unfiltered)]\n{raw_peers_block}\n\n"
        f"[Mediator's Unified Proposal & Contract Card (Round {round_num})]\n{prop_view}\n\n"
        f"[Mediator's Focus & Specific Question For You ({member_id})]\n"
        f"- Tension focus: {peer_relay}\n"
        f"- Question: {targeted_q}\n\n"
        "[Cross-Debate Rules]\n"
        "1. Direct Peer Rebuttals (`peer_rebuttals`): Respond directly by member ID (`to`) to each peer whose claims "
        "or counterexamples conflict with yours — explicitly `\"concede\"` valid points or `\"rebut\"` them citing exact "
        "files, symbols, and runtime conditions (verify against their worktree directly if unsure).\n"
        "2. Audit `dropped_from` and `contract_card` critically: never agree out of politeness if a required invariant, "
        "edge-case guard, or file action was dropped or left ambiguous.\n"
        "3. Choose exactly ONE verdict:\n"
        "   - AGREE: `contract_card` is concrete, preserves all required invariants, and resolves raised failure scenarios.\n"
        "   - AGREE_WITH_PATCH: Core design is sound, but `contract_card` needs specific bounded fix(es) (`patch_or_condition`).\n"
        "   - OBJECT: Proposal breaks an invariant, silently drops critical protection, or introduces a bug (MUST provide concrete "
        "falsifiable `counterexamples` with `{target, scenario, impact}`; vague preference without a failing scenario is invalid).\n"
        "4. Upstream Callback (`upstream_amendments`): If this discussion exposes an oversight in an earlier locked cluster, "
        "do NOT ask to restart that cluster — record `{target_cluster, gap, adjustment}` in `upstream_amendments`.\n"
        f"{final_rule}"
        "6. FORWARDING RULE: Only the JSON inside `<MOSS_MEMBER_CHALLENGE>` is forwarded. Put all rebuttals, patches, "
        "counterexamples, and file/symbol citations inside the JSON, keep prose outside minimal, and do NOT write "
        "`<MOSS_MEMBER_CHALLENGE>` in prose before the final block.\n"
        "7. Output strictly valid JSON (no comments, no trailing commas). Keys must follow the English schema; "
        "string values may concisely use English or Chinese.\n\n"
        "End your response with:\n"
        "<MOSS_MEMBER_CHALLENGE>\n"
        "{\n"
        f'  "cluster_id": "{cid}",\n'
        f'  "member_id": "{member_id}",\n'
        f'  "round": {round_num},\n'
        '  "peer_rebuttals": [\n'
        f'    {{"to": "{peer_example_id}", "position": "concede", "detail": "Direct concession or technical rebuttal citing exact file/symbol"}}\n'
        "  ],\n"
        '  "verdict": "AGREE",\n'
        '  "patch_or_condition": "",\n'
        '  "counterexamples": [\n'
        '    {"target": "Exact part of proposal or dropped item", "scenario": "Concrete failing input/state", "impact": "Exact breakage"}\n'
        "  ],\n"
        '  "upstream_amendments": []\n'
        "}\n"
        "</MOSS_MEMBER_CHALLENGE>"
    )


def _expected_scope_files(council: dict[str, Any]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    plan = council.get("plan") or {}
    for c in (plan.get("clusters") or []):
        for f in (c.get("files") or []):
            fs = str(f).strip()
            if fs and fs not in seen:
                seen.add(fs)
                ordered.append(fs)
    for item in (council.get("ledger") or []):
        for fa in (item.get("fileActions") or []):
            fs = str((fa or {}).get("file") or "").strip() if isinstance(fa, dict) else ""
            if fs and fs != "*" and fs not in seen:
                seen.add(fs)
                ordered.append(fs)
    for auto in (plan.get("auto_mergeable") or []):
        if isinstance(auto, dict):
            for f in (auto.get("files") or []):
                fs = str(f).strip()
                if fs and fs not in seen:
                    seen.add(fs)
                    ordered.append(fs)
    return ordered


def build_final_merge_prompt(
    council: dict[str, Any],
    consultation_reply: str = "",
    audit_breaches: str = "",
    evidence_dir: str = "",
) -> str:
    mediator = council.get("mediator") or {}
    med_cwd = str(mediator.get("cwd") or "").strip()
    med_real = os.path.realpath(med_cwd) if med_cwd else ""
    ctx = council.get("context") or {}
    meta_by_id = _member_meta_map(council)
    ev_dir = evidence_dir or _council_evidence_dir(str(council.get("id") or "council"), create=True)

    refs: list[str] = []
    has_separate_source = False
    for m in (council.get("members") or []):
        mid = m["memberId"]
        info = meta_by_id.get(mid) or {}
        m_cwd = str(info.get("cwd") or m.get("cwd") or "")
        m_real = os.path.realpath(m_cwd) if m_cwd else ""
        role = str(info.get("role") or m.get("role") or "author")
        if role == "advisor":
            tag = "[READ-ONLY ADVISOR]"
        elif med_real and m_real and med_real == m_real:
            tag = "[MERGE TARGET — shares Mediator working directory; apply merged edits here]"
        else:
            tag = "[READ-ONLY SOURCE — NEVER MODIFY THIS PATH]"
            has_separate_source = True
        refs.append(
            f"- {mid} ({info.get('displayName') or mid}, role={role}, "
            f"branch={info.get('branch') or 'n/a'}, head={info.get('head') or 'n/a'}, cwd={m_cwd or 'n/a'}) {tag}"
        )

    separate_guard = (
        "NEVER modify any participant's separate `[READ-ONLY SOURCE]` worktree listed above."
        if has_separate_source
        else "Keep edits cleanly scoped inside the target working directory."
    )
    scope_files = _expected_scope_files(council)
    scope_text = "\n".join(f"- {f}" for f in scope_files) if scope_files else "(See Contract Cards and Auto-Mergeable Items below)"
    auto_items = (council.get("plan") or {}).get("auto_mergeable") or []
    auto_text = json.dumps(auto_items, ensure_ascii=False, indent=2) if auto_items else "(None)"
    ledger_text = _format_ledger(council.get("ledger") or [])
    extra = f"\n[Follow-up Consultation Response From Participant(s)]\n{consultation_reply}\n" if consultation_reply else ""
    breach_section = (
        f"\n[POST-MERGE AUTHOR AUDIT BREACHES — MUST FIX BEFORE COMPLETING]\n{audit_breaches}\n"
        if audit_breaches
        else ""
    )

    return (
        "All discussion clusters are now LOCKED. You are the Mediator executing the final merged "
        f"implementation strictly inside your working directory ({med_cwd or 'your current worktree'}).\n\n"
        f"[Common Merge-Base]\n{ctx.get('baseSha') or 'unknown'}\n\n"
        f"[Participants & Worktree Boundaries]\n"
        + "\n".join(refs)
        + f"\n\n[Expected File Scope Checklist]\n{scope_text}\n\n"
        f"[Final Locked Decision Contract Cards (including upstream amendments)]\n{ledger_text}\n\n"
        f"[Auto-Mergeable Items]\n{auto_text}\n"
        f"{extra}"
        f"{breach_section}\n"
        "[Execution & Host-Verified Testing Rules]\n"
        f"1. Apply all combined changes strictly inside your working directory ({med_cwd or 'current cwd'}). {separate_guard}\n"
        "2. Honor EVERY `file_action`, `invariant`, `dropped` item, and `amends [Cx]` refinement in the Contract Cards above.\n"
        "3. Self-check before finishing: confirm zero `<<<<<<<` / `=======` / `>>>>>>>` conflict markers remain and compare "
        "`git status` against `[Expected File Scope Checklist]` so no agreed file was missed.\n"
        "4. ANTI-HALLUCINATION TEST EVIDENCE (MANDATORY FOR `status=\"COMPLETED\"`):\n"
        f"   - Run your verification commands capturing raw output and real exit code into `{ev_dir}/` WITHOUT masking failures via bare `| tee`:\n"
        f"     `(<test_cmd>) > {ev_dir}/test1.log 2>&1; rc=$?; echo \"[MOSS_EXIT=$rc]\" >> {ev_dir}/test1.log; tail -n 20 {ev_dir}/test1.log; (exit $rc)`\n"
        "   - Every entry in `tests_run` MUST be an object `{command, exit_code, log_path, output_tail}` pointing to the real "
        f"log file written under `{ev_dir}/`. Bare strings like `\"pytest -> pass\"` or nonexistent/stale `log_path` files are "
        "automatically REJECTED by the host verifier.\n"
        "   - HONEST EXIT HATCH: If tests genuinely cannot be executed in this environment (missing runtime/venv/dependencies or no test suite), "
        "do NOT fabricate a pass — set `\"status\": \"COMPLETED_UNVERIFIED\"` and state the exact reason in `\"unverified_reason\"`.\n"
        "5. If runtime tests expose an unexpected design interaction not caught during debate, set `status` to `\"NEEDS_CONSULTATION\"` "
        "and specify `consultation_needed`.\n"
        "6. Output strictly valid JSON inside `<MOSS_MERGE_RESULT>` (no comments, no trailing commas; do NOT write `<MOSS_MERGE_RESULT>` in prose before the final block).\n\n"
        "End your response with:\n"
        "<MOSS_MERGE_RESULT>\n"
        "{\n"
        '  "status": "COMPLETED",\n'
        '  "summary": "Concise summary of merged files and verified invariants",\n'
        '  "files_changed": ["path/to/file.py"],\n'
        '  "tests_run": [\n'
        "    {\n"
        '      "command": "pytest tests/ -q",\n'
        '      "exit_code": 0,\n'
        f'      "log_path": "{ev_dir}/test1.log",\n'
        '      "output_tail": "Last 5-15 raw lines from log"\n'
        "    }\n"
        "  ],\n"
        '  "unverified_reason": "",\n'
        '  "consultation_needed": {\n'
        '    "members": [],\n'
        '    "question": ""\n'
        "  }\n"
        "}\n"
        "</MOSS_MERGE_RESULT>"
    )


def build_merge_verification_repair_prompt(issues: list[str], evidence_dir: str) -> str:
    joined = "\n".join(f"- {it}" for it in issues)
    return (
        "Automated host verification of your `<MOSS_MERGE_RESULT>` FAILED for the following reason(s):\n"
        f"{joined}\n\n"
        "Fix any remaining git conflict markers if listed above. For test verification:\n"
        f"- Re-run your verification command(s) writing real logs into `{evidence_dir}/` using:\n"
        f"  `(<test_cmd>) > {evidence_dir}/test1.log 2>&1; rc=$?; echo \"[MOSS_EXIT=$rc]\" >> {evidence_dir}/test1.log; tail -n 20 {evidence_dir}/test1.log; (exit $rc)`\n"
        "- OR if tests genuinely cannot run in this environment, set `\"status\": \"COMPLETED_UNVERIFIED\"` with an honest `\"unverified_reason\"` (never fabricate test passes).\n"
        "Then emit the updated, strictly valid `<MOSS_MERGE_RESULT>` JSON."
    )


def build_post_merge_audit_prompt(council: dict[str, Any], member_id: str) -> str:
    mediator = council.get("mediator") or {}
    med_cwd = str(mediator.get("cwd") or "").strip()
    ctx = council.get("context") or {}
    base_sha = str(ctx.get("baseShaFull") or ctx.get("baseSha") or "HEAD")
    ledger_text = _format_ledger(council.get("ledger") or [])
    mres = council.get("mergeResult") or {}
    med_summary = _compact_one_line(mres.get("summary") or "", 500)

    return (
        "[STRICT READ-ONLY POST-MERGE CODE SPOT-CHECK]\n"
        f'You are Author Member "{member_id}" performing a 1-pass read-only verification of the final merged code '
        f"written by the Mediator in `{med_cwd}`.\n"
        "You MUST NOT edit any files, write to disk, or run mutating git commands in ANY directory.\n\n"
        f"[Merged Target Directory (READ-ONLY INSPECTION)]\n{med_cwd}\n"
        f"(Inspect actual merged code via read-only file reads, `git -C {med_cwd} status --short`, "
        f"or `git -C {med_cwd} diff {base_sha}`.)\n\n"
        f"[Mediator's Merge Summary]\n{med_summary}\n\n"
        f"[Locked Decision Contract Cards]\n{ledger_text}\n\n"
        "[Audit Rules — STRICT BOUNDARY]\n"
        "1. Check ONLY whether the actual code in the Merged Target Directory faithfully implements the locked "
        "`file_action`s, preserves the `invariant`s, and omits `dropped` items from the Contract Cards above.\n"
        "2. Do NOT re-open settled Phase 2 tradeoffs, propose new features, or nitpick style/formatting.\n"
        "3. Set `verdict` to `\"PASS\"` if all locked Contract Card actions and invariants affecting your scope are honored.\n"
        "4. Set `verdict` to `\"BREACH\"` ONLY if you find a concrete omission, inverted logic, or regression violating a locked "
        "Contract Card item — cite the exact `cluster_id`, `contract_item`, `location` (`file:line`), and `detail`.\n"
        "5. Output strictly valid JSON inside `<MOSS_MERGE_AUDIT>` (no comments, no trailing commas; do NOT write `<MOSS_MERGE_AUDIT>` in prose before the final block).\n\n"
        "End your response with:\n"
        "<MOSS_MERGE_AUDIT>\n"
        "{\n"
        f'  "member_id": "{member_id}",\n'
        '  "verdict": "PASS",\n'
        '  "breaches": []\n'
        "}\n"
        "</MOSS_MERGE_AUDIT>"
    )


def build_phase3_consultation_prompt(council: dict[str, Any], member_id: str, question: str) -> str:
    return (
        "[STRICT READ-ONLY ADVISORY MODE — POST-MERGE VERIFICATION CONSULTATION]\n"
        f'You are Member "{member_id}". The Mediator has applied the agreed merge and encountered '
        "an unexpected test/runtime issue that touches your design.\n"
        "You MUST NOT edit any files or run mutating commands.\n\n"
        f"[Locked Decision Contract Cards]\n{_format_ledger(council.get('ledger') or [])}\n\n"
        f"[Mediator's Runtime Question]\n{question}\n\n"
        "Provide a concise, concrete diagnosis and minimal fix recommendation."
    )


def build_format_repair_prompt(tag: str) -> str:
    return (
        f"Your previous reply did not contain a valid JSON object inside `<{tag}>...</{tag}>`. "
        f"Do NOT redo your work or edit any files — simply re-emit ONLY the strictly valid JSON "
        f"summary wrapped in `<{tag}>` and `</{tag}>` (no comments, no trailing commas)."
    )
