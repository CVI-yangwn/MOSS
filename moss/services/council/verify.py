"""Merge verification: conflict markers, scope coverage and host-side tests."""

from __future__ import annotations

import os
import re
from typing import Any

from .store import _git_run


# ---------------------------------------------------------------------------
# Deterministic Host Verification Helpers (Phase 1 & Phase 3 Hard Gates)
# ---------------------------------------------------------------------------

_GIT_CONFLICT_BOUNDARY_RE = re.compile(r"^(<{7}|>{7})(?: .*)?$")
_MOSS_EXIT_MARKER_RE = re.compile(r"\[MOSS_EXIT=(-?\d+)\]")


def _norm_rel_path(path: Any) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    norm = os.path.normpath(raw).replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return "" if norm in {".", ""} else norm


def _find_missing_overlap_files(council: dict[str, Any], plan: dict[str, Any]) -> list[str]:
    overlap = (council.get("context") or {}).get("overlapFiles") or {}
    if not overlap:
        return []
    covered: set[str] = set()
    for c in (plan.get("clusters") or []):
        if isinstance(c, dict):
            for f in (c.get("files") or []):
                nf = _norm_rel_path(f)
                if nf:
                    covered.add(nf)
    for item in (plan.get("auto_mergeable") or []):
        if isinstance(item, dict):
            for f in (item.get("files") or []):
                nf = _norm_rel_path(f)
                if nf:
                    covered.add(nf)
        elif isinstance(item, str):
            nf = _norm_rel_path(item)
            if nf:
                covered.add(nf)
    return sorted(f for f in overlap.keys() if _norm_rel_path(f) and _norm_rel_path(f) not in covered)


def _verify_worktree_no_conflicts(cwd: str) -> list[str]:
    """Deterministically verify zero unmerged git index entries or conflict markers in `cwd`."""
    if not cwd or not os.path.isdir(cwd):
        return []
    rc_top, top_out, _ = _git_run(cwd, ["rev-parse", "--show-toplevel"], timeout=4.0)
    if rc_top != 0 or not top_out.strip():
        return []
    repo_root = top_out.strip()
    issues: list[str] = []

    rc_u, unmerged_out, _ = _git_run(repo_root, ["ls-files", "-u"], timeout=5.0)
    if rc_u == 0 and unmerged_out.strip():
        unmerged_files: list[str] = []
        for ln in unmerged_out.splitlines():
            parts = ln.split("\t", 1)
            if len(parts) == 2 and parts[1].strip() not in unmerged_files:
                unmerged_files.append(parts[1].strip())
        if unmerged_files:
            issues.append(f"Unmerged git index entries remain in: {', '.join(unmerged_files[:10])}")

    rc_s, status_out, _ = _git_run(repo_root, ["status", "--porcelain"], timeout=5.0)
    candidate_files: list[str] = []
    if rc_s == 0 and status_out.strip():
        for raw_ln in status_out.splitlines():
            if len(raw_ln) < 4:
                continue
            xy = raw_ln[:2]
            if "D" in xy:
                continue
            rel = raw_ln[3:].strip()
            if " -> " in rel:
                rel = rel.split(" -> ", 1)[1].strip()
            rel = rel.strip('"')
            if rel and rel not in candidate_files:
                candidate_files.append(rel)

    marker_hits: list[str] = []
    for rel in candidate_files[:150]:
        full = os.path.join(repo_root, rel)
        if not os.path.isfile(full):
            continue
        try:
            if os.path.getsize(full) > 2_000_000:
                continue
            with open(full, encoding="utf-8", errors="replace") as fh:
                for lineno, line in enumerate(fh, start=1):
                    if _GIT_CONFLICT_BOUNDARY_RE.match(line.rstrip("\r\n")):
                        marker_hits.append(f"{rel}:{lineno}")
                        break
        except OSError:
            continue
    if marker_hits:
        issues.append(f"Unresolved git conflict markers (`<<<<<<<` / `>>>>>>>`) found in: {', '.join(marker_hits[:10])}")
    return issues


def _verify_phase3_tests_on_host(
    parsed: dict[str, Any],
    started_at: float,
) -> tuple[bool, bool, list[str], list[dict[str, Any]]]:
    """Validate `tests_run` entries directly against real host log files.

    Returns (verified_ok, hard_test_failure, issues, normalized_tests).
    """
    raw_tests = parsed.get("tests_run")
    if not isinstance(raw_tests, list) or not raw_tests:
        return (
            False,
            False,
            ["`tests_run` is empty; status='COMPLETED' requires at least one host-verifiable log_path object (or status='COMPLETED_UNVERIFIED')."],
            [],
        )

    issues: list[str] = []
    normalized: list[dict[str, Any]] = []
    hard_failure = False

    for idx, item in enumerate(raw_tests):
        if not isinstance(item, dict):
            issues.append(
                f"tests_run[{idx}] is a bare string ({str(item)[:90]!r}); bare '-> pass' claims without a host log file are rejected."
            )
            continue
        cmd = str(item.get("command") or "").strip()
        log_path = str(item.get("log_path") or item.get("logPath") or "").strip()
        if not cmd:
            issues.append(f"tests_run[{idx}] is missing `command`.")
            continue
        if not log_path or not os.path.isfile(log_path):
            issues.append(f"tests_run[{idx}] `log_path` does not exist on host: {log_path or '(missing)'}")
            continue
        try:
            st = os.stat(log_path)
            if st.st_size <= 0:
                issues.append(f"tests_run[{idx}] `log_path` is empty (0 bytes): {log_path}")
                continue
            if started_at > 0 and st.st_mtime < (started_at - 2.0):
                issues.append(f"tests_run[{idx}] `log_path` predates Phase 3 dispatch (stale log file): {log_path}")
                continue
            with open(log_path, "rb") as fh:
                if st.st_size > 24576:
                    fh.seek(-24576, os.SEEK_END)
                tail_text = fh.read().decode("utf-8", errors="replace")
        except OSError as exc:
            issues.append(f"tests_run[{idx}] could not read `{log_path}`: {exc}")
            continue

        markers = _MOSS_EXIT_MARKER_RE.findall(tail_text)
        eff_rc: int | None = None
        if markers:
            eff_rc = int(markers[-1])
        elif item.get("exit_code") is not None and not isinstance(item.get("exit_code"), bool):
            try:
                eff_rc = int(item["exit_code"])
            except (TypeError, ValueError):
                eff_rc = None

        if eff_rc is None:
            issues.append(f"tests_run[{idx}] missing integer `exit_code` / `[MOSS_EXIT=0]` marker in `{log_path}`.")
            continue
        raw_lines = [ln for ln in tail_text.splitlines() if not _MOSS_EXIT_MARKER_RE.fullmatch(ln.strip())]
        verified_tail = "\n".join(raw_lines[-15:]).strip()
        if eff_rc != 0:
            hard_failure = True
            issues.append(f"tests_run[{idx}] (`{cmd}`) exited with non-zero code {eff_rc} in `{log_path}`.")
            normalized.append({
                "command": cmd,
                "exit_code": eff_rc,
                "log_path": log_path,
                "verified_tail": verified_tail,
                "host_verified": True,
            })
            continue
        normalized.append({
            "command": cmd,
            "exit_code": 0,
            "log_path": log_path,
            "verified_tail": verified_tail,
            "host_verified": True,
        })

    verified_ok = bool(normalized) and not issues and not hard_failure
    return verified_ok, hard_failure, issues, normalized
