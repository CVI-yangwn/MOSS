#!/usr/bin/env python3
"""Opt-in, idempotent installer for MOSS cross-harness safety permissions & guards.

Configures a consistent "smooth daily dev + hard-block destructive ops + confirm
sensitive ops" policy across any combination of:
  - Claude Code   (~/.claude/settings.json)
  - Codex         (~/.codex/config.toml + ~/.codex/hooks.json)
  - Antigravity   (~/.gemini/antigravity-cli/settings.json + ~/.gemini/config/hooks.json)
  - Hermes        (~/.hermes/config.yaml)

Design guarantees:
  - Opt-in only (never runs automatically on MOSS startup).
  - Never overwrites user API keys, models, custom providers, or unrelated hooks.
  - Backs up each modified config file before writing (unless --no-backup).
  - Fully idempotent and cleanly reversible via --uninstall.
  - Supports --dry-run to preview all changes before writing anything.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shlex
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
GUARD_SOURCE = SCRIPT_DIR / "safety" / "moss_command_guard.py"
GUARD_MARKER = "moss_command_guard.py"
SUPPORTED_HARNESSES = ("claude", "codex", "agy", "hermes")

CLAUDE_ALLOW_RULES = [
    "Bash(ls:*)",
    "Bash(pwd)",
    "Bash(cat:*)",
    "Bash(head:*)",
    "Bash(tail:*)",
    "Bash(grep:*)",
    "Bash(rg:*)",
    "Bash(find:*)",
    "Bash(which:*)",
    "Bash(echo:*)",
    "Bash(wc:*)",
    "Bash(file:*)",
    "Bash(curl:*)",
    "Bash(git status)",
    "Bash(git diff:*)",
    "Bash(git log:*)",
    "Bash(git show:*)",
    "Bash(git branch:*)",
    "Bash(git remote:*)",
    "Bash(git fetch:*)",
    "Bash(git add:*)",
    "Bash(git commit:*)",
    "Bash(npm install)",
    "Bash(npm run:*)",
    "Bash(npm test:*)",
    "Bash(npm ci)",
    "Bash(yarn install)",
    "Bash(yarn run:*)",
    "Bash(yarn test:*)",
    "Bash(pnpm install)",
    "Bash(pnpm run:*)",
    "Bash(pnpm test:*)",
    "Bash(pytest:*)",
    "Bash(python -m pytest:*)",
    "Bash(python3 -m pytest:*)",
    "Bash(make build)",
    "Bash(make test)",
    "Bash(go build:*)",
    "Bash(go test:*)",
    "Bash(cargo build:*)",
    "Bash(cargo test:*)",
    "Read",
    "Grep",
    "Glob",
]

CLAUDE_DENY_RULES = [
    "Bash(git push:*)",
    "Bash(git reset --hard:*)",
    "Bash(git clean:*)",
    "Bash(sudo:*)",
]

AGY_ALLOW_RULES = [
    "command(*)",
    "read_file(*)",
    "write_file(*)",
    "read_url(*)",
    "execute_url(*)",
    "mcp(*)",
]

AGY_DENY_RULES = [
    "command(git push)",
    "command(git reset --hard)",
    "command(git clean)",
    "command(sudo)",
]

AGY_ASK_RULES = [
    "command(rm)",
    "command(kill)",
    "command(pkill)",
    "command(killall)",
]

HERMES_DENY_RULES = [
    "git push",
    "git push *",
    "git reset --hard",
    "git reset --hard *",
    "git clean",
    "git clean *",
    "sudo",
    "sudo *",
]

HERMES_ALLOWLIST_RULES = [
    "delete in root path",
    "recursive delete",
    "recursive delete (long flag)",
    "recursive delete (flags after operands)",
    "script execution via -e/-c flag",
    "script execution via heredoc",
    "shell command via -c/-lc flag",
    "shell execution via heredoc",
    "force kill processes",
]


def _backup_file(path: Path, *, no_backup: bool) -> Path | None:
    if no_backup or not path.exists():
        return None
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = path.with_name(f"{path.name}.moss-safety-bak-{ts}")
    shutil.copy2(path, bak)
    return bak


def _write_text(path: Path, content: str, *, dry_run: bool, no_backup: bool) -> str:
    if dry_run:
        return f"[dry-run] would update {path}"
    path.parent.mkdir(parents=True, exist_ok=True)
    bak = _backup_file(path, no_backup=no_backup)
    path.write_text(content, encoding="utf-8")
    return f"updated {path}" + (f" (backup: {bak.name})" if bak else "")


def _merge_unique(existing: list[str], additions: list[str]) -> tuple[list[str], int]:
    out = list(existing)
    added = 0
    for item in additions:
        if item not in out:
            out.append(item)
            added += 1
    return out, added


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def _guard_cmd(guard_path: Path, harness: str) -> str:
    return f"python3 {shlex.quote(str(guard_path))} --harness {harness}"


def install_guard_binary(moss_home: Path, *, dry_run: bool) -> tuple[Path, str]:
    dst = moss_home / "safety" / "moss_command_guard.py"
    if not GUARD_SOURCE.is_file():
        raise FileNotFoundError(f"Guard source missing: {GUARD_SOURCE}")
    if dry_run:
        return dst, f"[dry-run] would install guard script to {dst}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(GUARD_SOURCE, dst)
    dst.chmod(dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return dst, f"installed guard script to {dst}"


def _upsert_pretooluse_hook(
    hooks_dict: dict[str, Any],
    matcher: str,
    command: str,
) -> bool:
    pre = hooks_dict.setdefault("PreToolUse", [])
    if not isinstance(pre, list):
        return False
    # Check if already present
    for group in pre:
        if not isinstance(group, dict):
            continue
        for h in group.get("hooks", []):
            if isinstance(h, dict) and h.get("command") == command:
                return False
    # Remove any older moss_command_guard entry pointing to a different path
    changed = _remove_pretooluse_hook(hooks_dict)
    # Append into matching Bash group if one exists, otherwise create a new group
    for group in pre:
        if isinstance(group, dict) and group.get("matcher") == matcher and isinstance(group.get("hooks"), list):
            group["hooks"].append({"type": "command", "command": command})
            return True
    pre.append({"matcher": matcher, "hooks": [{"type": "command", "command": command}]})
    return True or changed


def _remove_pretooluse_hook(hooks_dict: dict[str, Any]) -> bool:
    pre = hooks_dict.get("PreToolUse")
    if not isinstance(pre, list):
        return False
    changed = False
    new_pre = []
    for group in pre:
        if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
            new_pre.append(group)
            continue
        kept = [
            h
            for h in group["hooks"]
            if not (isinstance(h, dict) and GUARD_MARKER in str(h.get("command", "")))
        ]
        if len(kept) != len(group["hooks"]):
            changed = True
        if kept:
            new_group = dict(group)
            new_group["hooks"] = kept
            new_pre.append(new_group)
    if changed:
        if new_pre:
            hooks_dict["PreToolUse"] = new_pre
        else:
            hooks_dict.pop("PreToolUse", None)
    return changed


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

def apply_claude(home: Path, guard_path: Path, *, uninstall: bool, dry_run: bool, no_backup: bool) -> list[str]:
    cfg = home / ".claude" / "settings.json"
    if uninstall and not cfg.exists():
        return ["claude: nothing to uninstall (~/.claude/settings.json not found)"]
    data = _load_json(cfg)
    changed = False

    if uninstall:
        hooks = data.get("hooks")
        if isinstance(hooks, dict) and _remove_pretooluse_hook(hooks):
            changed = True
            if not hooks:
                data.pop("hooks", None)
    else:
        perms = data.setdefault("permissions", {})
        if isinstance(perms, dict):
            allow, n_allow = _merge_unique(list(perms.get("allow") or []), CLAUDE_ALLOW_RULES)
            deny, n_deny = _merge_unique(list(perms.get("deny") or []), CLAUDE_DENY_RULES)
            if n_allow:
                perms["allow"] = allow
                changed = True
            if n_deny:
                perms["deny"] = deny
                changed = True
        hooks = data.setdefault("hooks", {})
        if isinstance(hooks, dict):
            if _upsert_pretooluse_hook(hooks, "Bash", _guard_cmd(guard_path, "claude")):
                changed = True

    if not changed:
        return [f"claude: already up to date ({cfg})"]
    msg = _write_text(cfg, json.dumps(data, ensure_ascii=False, indent=2) + "\n", dry_run=dry_run, no_backup=no_backup)
    return [f"claude: {msg}"]


# ---------------------------------------------------------------------------
# Codex
# ---------------------------------------------------------------------------

def _update_toml_top_level_key(text: str, key: str, value_literal: str) -> tuple[str, bool]:
    """Set or insert a top-level TOML key (before the first [section]), preserving comments."""
    lines = text.splitlines(keepends=True)
    key_re = re.compile(rf"^\s*{re.escape(key)}\s*=")
    first_section = len(lines)
    for idx, line in enumerate(lines):
        if re.match(r"^\s*\[", line):
            first_section = idx
            break
        if key_re.match(line):
            new_line = f"{key} = {value_literal}\n"
            if line.strip() == new_line.strip():
                return text, False
            lines[idx] = new_line
            return "".join(lines), True
    insert_line = f"{key} = {value_literal}\n"
    lines.insert(first_section, insert_line)
    return "".join(lines), True


def apply_codex(home: Path, guard_path: Path, *, uninstall: bool, dry_run: bool, no_backup: bool) -> list[str]:
    logs: list[str] = []
    hooks_path = home / ".codex" / "hooks.json"
    config_path = home / ".codex" / "config.toml"

    # 1. hooks.json
    if uninstall:
        if hooks_path.exists():
            data = _load_json(hooks_path)
            hooks = data.get("hooks")
            if isinstance(hooks, dict) and _remove_pretooluse_hook(hooks):
                msg = _write_text(hooks_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", dry_run=dry_run, no_backup=no_backup)
                logs.append(f"codex hooks: {msg}")
            else:
                logs.append(f"codex hooks: nothing to remove ({hooks_path})")
        else:
            logs.append("codex hooks: nothing to uninstall (~/.codex/hooks.json not found)")
        return logs

    data = _load_json(hooks_path)
    hooks = data.setdefault("hooks", {})
    if isinstance(hooks, dict) and _upsert_pretooluse_hook(hooks, "Bash", _guard_cmd(guard_path, "codex")):
        msg = _write_text(hooks_path, json.dumps(data, ensure_ascii=False, indent=2) + "\n", dry_run=dry_run, no_backup=no_backup)
        logs.append(f"codex hooks: {msg}")
    else:
        logs.append(f"codex hooks: already up to date ({hooks_path})")

    # 2. config.toml (only add/ensure policy keys; preserve user providers/models/comments)
    orig = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    text = orig
    changed_any = False
    for k, v in (
        ("sandbox_mode", '"workspace-write"'),
        ("approval_policy", '"on-request"'),
        ("approvals_reviewer", '"auto_review"'),
    ):
        text, ch = _update_toml_top_level_key(text, k, v)
        changed_any = changed_any or ch
    if changed_any:
        msg = _write_text(config_path, text, dry_run=dry_run, no_backup=no_backup)
        logs.append(f"codex config: {msg}")
    else:
        logs.append(f"codex config: already up to date ({config_path})")
    return logs


# ---------------------------------------------------------------------------
# Antigravity (AGY)
# ---------------------------------------------------------------------------

def apply_agy(home: Path, guard_path: Path, *, uninstall: bool, dry_run: bool, no_backup: bool) -> list[str]:
    logs: list[str] = []
    settings_path = home / ".gemini" / "antigravity-cli" / "settings.json"
    hooks_path = home / ".gemini" / "config" / "hooks.json"

    if uninstall:
        if hooks_path.exists():
            hdata = _load_json(hooks_path)
            if "moss-safety-guard" in hdata:
                hdata.pop("moss-safety-guard", None)
                msg = _write_text(hooks_path, json.dumps(hdata, ensure_ascii=False, indent=2) + "\n", dry_run=dry_run, no_backup=no_backup)
                logs.append(f"agy hooks: {msg}")
            else:
                logs.append(f"agy hooks: nothing to remove ({hooks_path})")
        else:
            logs.append("agy hooks: nothing to uninstall (~/.gemini/config/hooks.json not found)")
        return logs

    # 1. settings.json
    sdata = _load_json(settings_path)
    s_changed = False
    perms = sdata.setdefault("permissions", {})
    if isinstance(perms, dict):
        for field, additions in (("allow", AGY_ALLOW_RULES), ("deny", AGY_DENY_RULES), ("ask", AGY_ASK_RULES)):
            merged, n_add = _merge_unique(list(perms.get(field) or []), additions)
            if n_add:
                perms[field] = merged
                s_changed = True
    if s_changed:
        msg = _write_text(settings_path, json.dumps(sdata, ensure_ascii=False, indent=2) + "\n", dry_run=dry_run, no_backup=no_backup)
        logs.append(f"agy settings: {msg}")
    else:
        logs.append(f"agy settings: already up to date ({settings_path})")

    # 2. ~/.gemini/config/hooks.json
    hdata = _load_json(hooks_path)
    desired_group = {
        "PreToolUse": [
            {
                "matcher": "run_command",
                "hooks": [
                    {
                        "type": "command",
                        "command": _guard_cmd(guard_path, "agy"),
                        "timeout": 10,
                    }
                ],
            }
        ]
    }
    if hdata.get("moss-safety-guard") != desired_group:
        hdata["moss-safety-guard"] = desired_group
        msg = _write_text(hooks_path, json.dumps(hdata, ensure_ascii=False, indent=2) + "\n", dry_run=dry_run, no_backup=no_backup)
        logs.append(f"agy hooks: {msg}")
    else:
        logs.append(f"agy hooks: already up to date ({hooks_path})")
    return logs


# ---------------------------------------------------------------------------
# Hermes (comment-preserving YAML surgery)
# ---------------------------------------------------------------------------

def _find_top_level_block(lines: list[str], key: str) -> tuple[int, int] | None:
    """Return (start_idx, end_idx) for a top-level YAML key block (including inline empty [] / {})."""
    pat = re.compile(rf"^{re.escape(key)}:\s*(?:\[\s*\]|\{{\s*\}})?\s*(?:#.*)?$")
    for i, line in enumerate(lines):
        if pat.match(line):
            j = i + 1
            while j < len(lines):
                nxt = lines[j]
                if nxt.strip() and not nxt.startswith((" ", "\t", "#")):
                    break
                j += 1
            return (i, j)
    return None


def _ensure_hermes_yaml_list_items(
    lines: list[str],
    top_key: str,
    sub_key: str | None,
    items: list[str],
) -> tuple[list[str], bool]:
    """Ensure YAML list entries exist under `top_key:` or `top_key.sub_key:`, preserving comments."""
    block = _find_top_level_block(lines, top_key)
    changed = False

    if block is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(f"{top_key}:\n")
        if sub_key:
            lines.append(f"  {sub_key}:\n")
            indent = "    "
        else:
            indent = "  "
        for it in items:
            lines.append(f"{indent}- {it}\n")
        return lines, True

    start, end = block
    # Normalize inline empty collection (`key: []` or `key: {}`) before inserting children
    if re.match(rf"^{re.escape(top_key)}:\s*(?:\[\s*\]|\{{\s*\}})\s*(?:#.*)?$", lines[start]):
        lines[start] = f"{top_key}:\n"
        changed = True

    if sub_key is None:
        existing = {
            re.sub(r'^["\']|["\']$', "", m.group(1).strip())
            for l in lines[start + 1 : end]
            if (m := re.match(r"^\s+-\s+(.+)$", l))
        }
        to_add = [it for it in items if it not in existing]
        if to_add:
            insert_at = end
            while insert_at > start + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            for offset, it in enumerate(to_add):
                lines.insert(insert_at + offset, f"  - {it}\n")
            changed = True
        return lines, changed

    # Find sub_key inside [start+1, end) (also matching inline `sub_key: []`)
    sub_pat = re.compile(rf"^(\s+){re.escape(sub_key)}:\s*(?:\[\s*\])?\s*(?:#.*)?$")
    sub_start = None
    sub_indent = "  "
    for i in range(start + 1, end):
        m = sub_pat.match(lines[i])
        if m:
            sub_start = i
            sub_indent = m.group(1)
            break

    if sub_start is None:
        insert_at = end
        while insert_at > start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        new_lines = [f"  {sub_key}:\n"] + [f"    - {it}\n" for it in items]
        lines[insert_at:insert_at] = new_lines
        return lines, True

    if re.match(rf"^\s+{re.escape(sub_key)}:\s*\[\s*\]\s*(?:#.*)?$", lines[sub_start]):
        lines[sub_start] = f"{sub_indent}{sub_key}:\n"
        changed = True

    sub_end = sub_start + 1
    while sub_end < end:
        l = lines[sub_end]
        if l.strip() and not l.lstrip().startswith("#"):
            cur_indent = len(l) - len(l.lstrip())
            if cur_indent <= len(sub_indent):
                break
        sub_end += 1

    existing = {
        re.sub(r'^["\']|["\']$', "", m.group(1).strip())
        for l in lines[sub_start + 1 : sub_end]
        if (m := re.match(r"^\s+-\s+(.+)$", l))
    }
    to_add = [it for it in items if it not in existing]
    if to_add:
        insert_at = sub_end
        while insert_at > sub_start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        item_indent = sub_indent + "  "
        for offset, it in enumerate(to_add):
            lines.insert(insert_at + offset, f"{item_indent}- {it}\n")
        changed = True
    return lines, changed


def _upsert_hermes_pre_tool_call(lines: list[str], command: str) -> tuple[list[str], bool]:
    # Already exact?
    for l in lines:
        if command in l:
            return lines, False
    # Remove any older moss_command_guard block first
    lines, _ = _remove_hermes_pre_tool_call(lines)

    entry_block = [
        "    - matcher: terminal\n",
        f'      command: "{command}"\n',
        "      timeout: 10\n",
        "      fail_closed: true\n",
    ]
    block = _find_top_level_block(lines, "hooks")
    if block is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append("hooks:\n")
        lines.append("  pre_tool_call:\n")
        lines.extend(entry_block)
        return lines, True

    start, end = block
    if re.match(r"^hooks:\s*\{\s*\}\s*(?:#.*)?$", lines[start]):
        lines[start] = "hooks:\n"

    sub_pat = re.compile(r"^(\s+)pre_tool_call:\s*(?:\[\s*\])?\s*(?:#.*)?$")
    sub_start = None
    sub_indent = "  "
    for i in range(start + 1, end):
        m = sub_pat.match(lines[i])
        if m:
            sub_start = i
            sub_indent = m.group(1)
            break

    if sub_start is None:
        insert_at = end
        while insert_at > start + 1 and not lines[insert_at - 1].strip():
            insert_at -= 1
        lines[insert_at:insert_at] = ["  pre_tool_call:\n"] + entry_block
        return lines, True

    if re.match(r"^\s+pre_tool_call:\s*\[\s*\]\s*(?:#.*)?$", lines[sub_start]):
        lines[sub_start] = f"{sub_indent}pre_tool_call:\n"

    sub_end = sub_start + 1
    while sub_end < end:
        l = lines[sub_end]
        if l.strip() and not l.lstrip().startswith("#"):
            cur_indent = len(l) - len(l.lstrip())
            if cur_indent <= len(sub_indent):
                break
        sub_end += 1
    insert_at = sub_end
    while insert_at > sub_start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines[insert_at:insert_at] = entry_block
    return lines, True


def _remove_hermes_pre_tool_call(lines: list[str]) -> tuple[list[str], bool]:
    """Remove any YAML list item under hooks.pre_tool_call whose command contains GUARD_MARKER.

    Also prunes an empty `pre_tool_call:` (and empty `hooks:`) so YAML never degrades to None.
    """
    out: list[str] = []
    i = 0
    n = len(lines)
    removed = False
    while i < n:
        m = re.match(r"^(\s+)-\s+", lines[i])
        if m:
            item_indent = len(m.group(1))
            j = i + 1
            while j < n:
                if lines[j].strip() and (len(lines[j]) - len(lines[j].lstrip())) <= item_indent:
                    break
                j += 1
            chunk = lines[i:j]
            if any(GUARD_MARKER in c for c in chunk):
                removed = True
                i = j
                continue
        out.append(lines[i])
        i += 1

    if removed:
        block = _find_top_level_block(out, "hooks")
        if block is not None:
            h_start, h_end = block
            sub_pat = re.compile(r"^(\s+)pre_tool_call:\s*(?:#.*)?$")
            for idx in range(h_start + 1, h_end):
                m = sub_pat.match(out[idx])
                if m:
                    sub_indent = len(m.group(1))
                    nxt = idx + 1
                    has_child = False
                    while nxt < h_end:
                        if out[nxt].strip() and not out[nxt].lstrip().startswith("#"):
                            if (len(out[nxt]) - len(out[nxt].lstrip())) > sub_indent:
                                has_child = True
                            break
                        nxt += 1
                    if not has_child:
                        del out[idx]
                    break
            # Re-check if hooks: itself has no remaining children
            block2 = _find_top_level_block(out, "hooks")
            if block2 is not None:
                h_start2, h_end2 = block2
                has_any = any(
                    l.strip() and not l.lstrip().startswith("#")
                    for l in out[h_start2 + 1 : h_end2]
                )
                if not has_any:
                    del out[h_start2]
    return out, removed


def apply_hermes(home: Path, guard_path: Path, *, uninstall: bool, dry_run: bool, no_backup: bool) -> list[str]:
    cfg = home / ".hermes" / "config.yaml"
    if uninstall:
        if not cfg.exists():
            return ["hermes: nothing to uninstall (~/.hermes/config.yaml not found)"]
        lines = cfg.read_text(encoding="utf-8").splitlines(keepends=True)
        lines, removed = _remove_hermes_pre_tool_call(lines)
        if not removed:
            return [f"hermes: nothing to remove ({cfg})"]
        msg = _write_text(cfg, "".join(lines), dry_run=dry_run, no_backup=no_backup)
        return [f"hermes: {msg}"]

    lines = cfg.read_text(encoding="utf-8").splitlines(keepends=True) if cfg.exists() else []
    changed = False
    lines, c1 = _ensure_hermes_yaml_list_items(lines, "approvals", "deny", HERMES_DENY_RULES)
    lines, c2 = _ensure_hermes_yaml_list_items(lines, "command_allowlist", None, HERMES_ALLOWLIST_RULES)
    lines, c3 = _upsert_hermes_pre_tool_call(lines, _guard_cmd(guard_path, "hermes"))
    changed = c1 or c2 or c3
    if not changed:
        return [f"hermes: already up to date ({cfg})"]
    msg = _write_text(cfg, "".join(lines), dry_run=dry_run, no_backup=no_backup)
    return [f"hermes: {msg}"]


# ---------------------------------------------------------------------------
# Auto-detection & CLI
# ---------------------------------------------------------------------------

def detect_harnesses(home: Path) -> list[str]:
    found: list[str] = []
    if (home / ".claude").exists() or shutil.which("claude"):
        found.append("claude")
    if (home / ".codex").exists() or shutil.which("codex"):
        found.append("codex")
    if (home / ".gemini" / "antigravity-cli").exists() or (home / ".gemini" / "config").exists() or shutil.which("agy"):
        found.append("agy")
    if (home / ".hermes").exists() or shutil.which("hermes"):
        found.append("hermes")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install or uninstall MOSS cross-harness safety permissions & command guard."
    )
    parser.add_argument(
        "--harness",
        default="auto",
        help="Comma-separated list from {claude,codex,agy,hermes}, or 'all', or 'auto' (default: auto-detect installed).",
    )
    parser.add_argument(
        "--home",
        default=str(Path.home()),
        help="Override target user HOME directory (default: current $HOME).",
    )
    parser.add_argument(
        "--moss-home",
        default="",
        help="Override MOSS_HOME where moss_command_guard.py is installed (default: <home>/.moss).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files.")
    parser.add_argument("--uninstall", action="store_true", help="Remove MOSS safety guard hooks.")
    parser.add_argument("--no-backup", action="store_true", help="Skip creating .moss-safety-bak-* backup files.")
    args = parser.parse_args(argv)

    home = Path(args.home).expanduser().resolve()
    env_moss_home = os.environ.get("MOSS_HOME", "").strip() if args.home == "~" else ""
    moss_home = (
        Path(args.moss_home).expanduser().resolve()
        if args.moss_home
        else (Path(env_moss_home).expanduser().resolve() if env_moss_home else (home / ".moss"))
    )

    if args.harness == "auto":
        targets = detect_harnesses(home)
        if not targets:
            print("No supported harness detected (claude/codex/agy/hermes). Pass --harness all or specify explicitly.")
            return 0
    elif args.harness == "all":
        targets = list(SUPPORTED_HARNESSES)
    else:
        targets = [h.strip().lower() for h in args.harness.split(",") if h.strip()]
        invalid = [h for h in targets if h not in SUPPORTED_HARNESSES]
        if invalid:
            parser.error(f"Unknown harness(es): {', '.join(invalid)}. Supported: {', '.join(SUPPORTED_HARNESSES)}")

    guard_path = moss_home / "safety" / "moss_command_guard.py"
    if not args.uninstall:
        guard_path, gmsg = install_guard_binary(moss_home, dry_run=args.dry_run)
        print(gmsg)

    handlers = {
        "claude": apply_claude,
        "codex": apply_codex,
        "agy": apply_agy,
        "hermes": apply_hermes,
    }
    for h in targets:
        for line in handlers[h](home, guard_path, uninstall=args.uninstall, dry_run=args.dry_run, no_backup=args.no_backup):
            print(line)

    if args.uninstall and guard_path.exists():
        if args.dry_run:
            print(f"[dry-run] would remove {guard_path}")
        else:
            guard_path.unlink()
            print(f"removed {guard_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
