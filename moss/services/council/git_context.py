"""Worktree discovery and the Phase 0 git context snapshot."""

from __future__ import annotations

import os
import re
import time
from typing import Any

from .store import (
    _MAX_MEMBER_DIFF_CHARS,
    _MAX_MEMBER_STAT_CHARS,
    _MAX_MERGE_TREE_CHARS,
    _git_run,
    _git_status_fingerprint,
)


def list_repo_worktrees(cwd: str) -> list[dict[str, Any]]:
    """Run read-only ``git worktree list --porcelain`` for the repo containing ``cwd``."""
    if not cwd or not os.path.isdir(cwd):
        return []
    rc, out, _ = _git_run(cwd, ["worktree", "list", "--porcelain"], timeout=5.0)
    if rc != 0 or not out.strip():
        return []
    items: list[dict[str, Any]] = []
    cur: dict[str, Any] = {}
    for raw_line in out.splitlines() + [""]:
        line = raw_line.strip()
        if not line:
            if cur.get("path"):
                path = cur["path"]
                branch = cur.get("branch") or ""
                head = cur.get("head") or ""
                label_branch = branch or (f"detached@{head[:8]}" if head else "detached")
                items.append({
                    "path": path,
                    "branch": label_branch,
                    "head": head[:12],
                    "detached": bool(cur.get("detached")),
                    "name": os.path.basename(path.rstrip("/")) or path,
                })
            cur = {}
            continue
        if line.startswith("worktree "):
            cur["path"] = line[len("worktree "):].strip()
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            cur["branch"] = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        elif line == "detached":
            cur["detached"] = True
    return items


def collect_council_worktrees(council: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect unique git worktrees reachable from Mediator or any Member cwd."""
    seen_roots: set[str] = set()
    seen_paths: set[str] = set()
    result: list[dict[str, Any]] = []
    candidate_cwds = []
    med = council.get("mediator") or {}
    if med.get("cwd"):
        candidate_cwds.append(str(med["cwd"]))
    for m in (council.get("members") or []):
        if m.get("cwd"):
            candidate_cwds.append(str(m["cwd"]))
    for cwd in candidate_cwds:
        if not os.path.isdir(cwd):
            continue
        rc, common, _ = _git_run(cwd, ["rev-parse", "--git-common-dir"], timeout=4.0)
        root_key = os.path.realpath(os.path.join(cwd, common.strip())) if rc == 0 and common.strip() else os.path.realpath(cwd)
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        for wt in list_repo_worktrees(cwd):
            rp = os.path.realpath(wt["path"])
            if rp not in seen_paths:
                seen_paths.add(rp)
                result.append(wt)
    return result


def inspect_member_git(cwd: str) -> dict[str, Any]:
    """Read git repo metadata for a member's working directory (no clean requirement)."""
    if not cwd or not os.path.isdir(cwd):
        return {"isGit": False, "repoRoot": "", "branch": "", "head": "", "status": "", "statusHash": "", "dirty": False}
    rc, root_out, _ = _git_run(cwd, ["rev-parse", "--show-toplevel"], timeout=4.0)
    if rc != 0 or not root_out.strip():
        return {"isGit": False, "repoRoot": "", "branch": "", "head": "", "status": "", "statusHash": "", "dirty": False}
    rc_b, br_out, _ = _git_run(cwd, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=4.0)
    rc_h, head_out, _ = _git_run(cwd, ["rev-parse", "HEAD"], timeout=4.0)
    rc_c, common_out, _ = _git_run(cwd, ["rev-parse", "--git-common-dir"], timeout=4.0)
    common_dir = common_out.strip() if rc_c == 0 else ""
    if common_dir and not os.path.isabs(common_dir):
        common_dir = os.path.abspath(os.path.join(cwd, common_dir))
    status_text, status_hash = _git_status_fingerprint(cwd)
    return {
        "isGit": True,
        "repoRoot": root_out.strip(),
        "gitCommonDir": common_dir,
        "branch": br_out.strip() if rc_b == 0 else "",
        "head": head_out.strip() if rc_h == 0 else "",
        "status": status_text,
        "statusHash": status_hash,
        "dirty": bool(status_text),
    }


def collect_council_git_context(members: list[dict[str, Any]], mediator: dict[str, Any] | None = None) -> dict[str, Any]:
    """Capture merge-base, per-member diffs (incl. uncommitted), and read-only merge-tree conflicts."""
    git_infos: dict[str, dict[str, Any]] = {}
    for m in members:
        mid = m["memberId"]
        git_infos[mid] = inspect_member_git(str(m.get("cwd") or ""))

    # Find author members sharing a git repo (exclude pure read-only advisors so they
    # never skew merge-base or conflict detection even if their cwd is in the repo).
    med_git = inspect_member_git(str((mediator or {}).get("cwd") or "")) if mediator else {"isGit": False}
    git_members = [
        m for m in members
        if git_infos[m["memberId"]].get("isGit") and str(m.get("role") or "author") != "advisor"
    ]
    base_sha = ""
    anchor_cwd = ""

    if git_members:
        anchor_cwd = str(git_members[0].get("cwd") or "")
        heads = []
        seen_heads = set()
        for m in git_members:
            h = git_infos[m["memberId"]].get("head") or ""
            if h and h not in seen_heads:
                seen_heads.add(h)
                heads.append(h)
        if med_git.get("isGit") and med_git.get("head") and med_git["head"] not in seen_heads:
            # Include mediator's HEAD only if only 1 distinct member head exists
            if len(heads) == 1:
                heads.append(med_git["head"])
        if len(heads) >= 2:
            rc, out, _ = _git_run(anchor_cwd, ["merge-base", "--octopus", *heads], timeout=6.0)
            if rc == 0 and out.strip():
                base_sha = out.strip().splitlines()[0]
            else:
                # Pairwise fallback
                cur = heads[0]
                for other in heads[1:]:
                    rc2, out2, _ = _git_run(anchor_cwd, ["merge-base", cur, other], timeout=6.0)
                    if rc2 == 0 and out2.strip():
                        cur = out2.strip().splitlines()[0]
                base_sha = cur
        elif len(heads) == 1:
            # Single head (e.g. uncommitted changes on same base commit)
            base_sha = heads[0]

    member_diffs: dict[str, dict[str, Any]] = {}
    touched_by_file: dict[str, list[str]] = {}

    for m in members:
        mid = m["memberId"]
        info = git_infos[mid]
        cwd = str(m.get("cwd") or "")
        explicit_advisor = str(m.get("role") or "") == "advisor"
        diff_text = ""
        files: list[str] = []
        stat_text = ""
        if info.get("isGit") and cwd and not explicit_advisor:
            if base_sha:
                # Diff against base_sha directly against the working tree (captures BOTH commits + uncommitted edits!)
                rc_s, stat_out, _ = _git_run(cwd, ["diff", "--stat", "--no-color", base_sha], timeout=8.0)
                rc_n, name_out, _ = _git_run(cwd, ["diff", "--name-only", base_sha], timeout=6.0)
                rc_d, d_out, _ = _git_run(cwd, ["diff", "--no-color", base_sha], timeout=10.0)
                if rc_s == 0:
                    stat_text = stat_out.strip()
                if rc_n == 0:
                    files = [line.strip() for line in name_out.splitlines() if line.strip()]
                if rc_d == 0:
                    diff_text = d_out.strip()
            else:
                rc_s, stat_out, _ = _git_run(cwd, ["diff", "--stat", "--no-color", "HEAD"], timeout=8.0)
                rc_n, name_out, _ = _git_run(cwd, ["diff", "--name-only", "HEAD"], timeout=6.0)
                rc_d, d_out, _ = _git_run(cwd, ["diff", "--no-color", "HEAD"], timeout=10.0)
                if rc_s == 0:
                    stat_text = stat_out.strip()
                if rc_n == 0:
                    files = [line.strip() for line in name_out.splitlines() if line.strip()]
                if rc_d == 0:
                    diff_text = d_out.strip()
            # Also list untracked files (excluding ignored) so newly created files are visible
            rc_u, u_out, _ = _git_run(cwd, ["ls-files", "--others", "--exclude-standard"], timeout=5.0)
            untracked = [line.strip() for line in u_out.splitlines() if line.strip()] if rc_u == 0 else []
            for uf in untracked:
                if uf not in files:
                    files.append(uf)
            if untracked:
                diff_text = (diff_text + "\n\n[Untracked new files]\n" + "\n".join(f"+ {uf}" for uf in untracked[:30])).strip()

        truncated = False
        if len(diff_text) > _MAX_MEMBER_DIFF_CHARS:
            diff_text = diff_text[:_MAX_MEMBER_DIFF_CHARS] + f"\n... [diff truncated at {_MAX_MEMBER_DIFF_CHARS} chars; inspect worktree at {cwd} for full file]"
            truncated = True

        for f in files:
            touched_by_file.setdefault(f, []).append(mid)

        role = m.get("role") or ("author" if (files or diff_text) else "advisor")
        member_diffs[mid] = {
            "memberId": mid,
            "role": role,
            "harness": m.get("harness") or "",
            "displayName": m.get("displayName") or mid,
            "cwd": cwd,
            "branch": info.get("branch") or "",
            "head": (info.get("head") or "")[:12],
            "dirty": bool(info.get("dirty")),
            "statusHash": info.get("statusHash") or "",
            "files": files[:250],
            "stat": stat_text[:_MAX_MEMBER_STAT_CHARS],
            "diff": diff_text,
            "truncated": truncated,
        }

    # Pairwise read-only git merge-tree conflict simulation (zero side effects on any worktree)
    merge_tree_notes: list[str] = []
    author_ids = [mid for mid, d in member_diffs.items() if d["role"] == "author" and git_infos[mid].get("head")]
    if anchor_cwd and len(author_ids) >= 2:
        for i in range(len(author_ids)):
            for j in range(i + 1, len(author_ids)):
                a_id, b_id = author_ids[i], author_ids[j]
                h_a = git_infos[a_id]["head"]
                h_b = git_infos[b_id]["head"]
                if h_a == h_b:
                    continue
                rc, out, err = _git_run(anchor_cwd, ["merge-tree", "--write-tree", "--name-only", h_a, h_b], timeout=8.0)
                if rc == 1 and (out.strip() or err.strip()):
                    lines = [ln for ln in (out + "\n" + err).splitlines() if ln.strip()]
                    # Skip the first tree-oid line
                    body = "\n".join(lines[1:] if len(lines) > 1 and re.fullmatch(r"[0-9a-f]{40}", lines[0].strip()) else lines)
                    merge_tree_notes.append(f"Pair {a_id} ({h_a[:8]}) vs {b_id} ({h_b[:8]}):\n{body}")
                elif rc == 0:
                    merge_tree_notes.append(f"Pair {a_id} vs {b_id}: clean textual merge on committed HEADs (check uncommitted edits and semantic conflicts).")

    overlap_files = {f: mids for f, mids in touched_by_file.items() if len(mids) >= 2}
    merge_tree_text = "\n\n".join(merge_tree_notes)
    if len(merge_tree_text) > _MAX_MERGE_TREE_CHARS:
        merge_tree_text = merge_tree_text[:_MAX_MERGE_TREE_CHARS] + "\n... [truncated]"

    return {
        "baseSha": base_sha[:12] if base_sha else "",
        "baseShaFull": base_sha,
        "overlapFiles": overlap_files,
        "mergeTreeConflicts": merge_tree_text,
        "memberDiffs": member_diffs,
        "capturedAt": time.time(),
    }
