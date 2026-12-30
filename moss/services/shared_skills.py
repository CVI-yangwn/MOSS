"""Unified on-demand shared skills directory (~/.moss/shared_skills).

Each subdirectory (or symlink) under SHARED_SKILLS_DIR represents a namespace
(e.g. ``claude``, ``codex``, ``agy``, ``hermes``, ``pi``, or custom folders).
Skills are exposed to the MOSS slash palette as ``/<namespace>:<skill-name>``
and expanded only when explicitly invoked by the user, avoiding automatic
system-prompt injection across harnesses.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from . import __name__ as _pkg_name  # noqa: F401

SHARED_SKILLS_DIR = os.path.expanduser(
    os.environ.get("MOSS_SHARED_SKILLS_DIR", os.path.join(os.environ.get("MOSS_HOME", "~/.moss"), "shared_skills"))
)

# Candidate native skills directories per harness namespace (first existing wins).
DEFAULT_HARNESS_SKILL_SOURCES: dict[str, tuple[str, ...]] = {
    "claude": ("~/.claude/skills",),
    "codex": ("~/.codex/skills", "~/.agents/skills"),
    "agy": (
        "~/.gemini/antigravity-cli/skills",
        "~/.gemini/skills",
        "~/.gemini/antigravity-cli/builtin/skills",
    ),
    "hermes": ("~/.hermes/skills",),
}

_MAX_DEPTH = 3
_VALID_NS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_VALID_SKILL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def ensure_shared_skills_links(
    base_dir: str | None = None,
    sources: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, str]:
    """Create ~/.moss/shared_skills and symlink existing harness skill dirs.

    Never overwrites a real (non-symlink) directory or an existing valid symlink
    that the user customized. Broken symlinks are refreshed if a valid source exists.
    """
    root = os.path.expanduser(base_dir or SHARED_SKILLS_DIR)
    source_map = DEFAULT_HARNESS_SKILL_SOURCES if sources is None else sources
    linked: dict[str, str] = {}
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        return linked

    for ns, candidates in source_map.items():
        if not _VALID_NS_RE.match(ns):
            continue
        dst = os.path.join(root, ns)
        if os.path.exists(dst) and not os.path.islink(dst):
            # User-managed real directory: keep untouched.
            linked[ns] = os.path.realpath(dst)
            continue
        if os.path.islink(dst) and os.path.isdir(dst):
            # Existing valid symlink: keep untouched.
            linked[ns] = os.path.realpath(dst)
            continue
        target = ""
        for cand in candidates:
            expanded = os.path.expanduser(cand)
            if os.path.isdir(expanded):
                target = os.path.realpath(expanded)
                break
        if not target:
            continue
        try:
            if os.path.islink(dst):
                os.unlink(dst)
            os.symlink(target, dst, target_is_directory=True)
            linked[ns] = target
        except OSError:
            continue
    return linked


def _iter_skill_files(root_dir: str, max_depth: int = _MAX_DEPTH) -> list[str]:
    """Find SKILL.md / skill.md files up to max_depth while following symlinks safely."""
    found: list[str] = []
    visited_dirs: set[str] = set()

    def _walk(cur: str, depth: int) -> None:
        real = os.path.realpath(cur)
        if real in visited_dirs:
            return
        visited_dirs.add(real)
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            return
        # Check if this directory itself is a skill directory (depth >= 1)
        if depth >= 1:
            for fname in ("SKILL.md", "skill.md"):
                candidate = os.path.join(cur, fname)
                if os.path.isfile(candidate):
                    found.append(candidate)
                    return
        if depth >= max_depth:
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=True):
                    _walk(entry.path, depth + 1)
            except OSError:
                continue

    _walk(root_dir, 0)
    return found


def discover_shared_skills(
    base_dir: str | None = None,
    *,
    ensure_links: bool = True,
) -> list[dict[str, Any]]:
    """Scan SHARED_SKILLS_DIR/<namespace>/**/{SKILL.md,skill.md} for /ns:skill commands."""
    from ..sessions.skills import _parse_skill_frontmatter

    root = os.path.expanduser(base_dir or SHARED_SKILLS_DIR)
    if ensure_links:
        ensure_shared_skills_links(root)
    if not os.path.isdir(root):
        return []

    result: list[dict[str, Any]] = []
    seen_cmds: set[str] = set()
    try:
        ns_entries = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return []

    for ns_entry in ns_entries:
        ns = ns_entry.name
        if ns.startswith(".") or not _VALID_NS_RE.match(ns):
            continue
        try:
            if not ns_entry.is_dir(follow_symlinks=True):
                continue
        except OSError:
            continue

        for skill_file in _iter_skill_files(ns_entry.path):
            real_file = os.path.realpath(skill_file)
            real_dir = os.path.dirname(real_file)
            meta = _parse_skill_frontmatter(real_file) or {}
            raw_name = str(meta.get("name") or Path(skill_file).parent.name).strip()
            skill_name = raw_name if _VALID_SKILL_RE.match(raw_name) else Path(skill_file).parent.name
            if not _VALID_SKILL_RE.match(skill_name):
                continue
            cmd = f"/{ns}:{skill_name}"
            cmd_key = cmd.lower()
            if cmd_key in seen_cmds:
                continue
            seen_cmds.add(cmd_key)
            desc = str(meta.get("description") or "").strip()
            result.append({
                "name": f"{ns}:{skill_name}",
                "cmd": cmd,
                "desc": f"[{ns}] {desc}" if desc else f"[{ns}] {real_dir}",
                "type": "shared_skill",
                "namespace": ns,
                "skillDir": real_dir,
                "skillFile": real_file,
            })

    return result
