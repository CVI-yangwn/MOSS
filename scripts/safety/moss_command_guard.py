#!/usr/bin/env python3
"""MOSS unified cross-harness command safety guard.

Enforces a single consistent policy across Claude Code, Codex, Antigravity (AGY),
and Hermes:

- Allow seamlessly: normal dev commands, plus `rm` whose targets ALL resolve
  strictly inside `/tmp/` (via `os.path.realpath`, preventing `..` traversal).
- Hard block (deny):
  - `sudo`
  - `git push`, `git clean`, `git reset --hard` (including global git flags like `git -C`)
  - `rm` with BOTH recursive (`-r`/`-R`/`--recursive`) and force (`-f`/`--force`)
    targeting anything outside `/tmp/` (or unresolvable shell expansions)
- Ask confirmation (approve):
  - Any other `rm` targeting outside `/tmp/` (e.g. `rm file`, `rm -r dir`)
  - `kill`, `pkill`, `killall`
- Inspects wrapped commands (`env`, `nohup`, `nice`, `timeout`, `command`, etc.),
  recursively inspects `sh`/`bash`/`zsh`/`dash`/`ksh -c` payloads, and inspects
  `$(...)` / backtick command substitutions without false-positiving on quoted
  commit messages or string arguments.

Usage:
    python3 moss_command_guard.py --harness claude|codex|agy|hermes
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from typing import Any

TMP_PREFIX = "/tmp/"
TMP_PREFIXES = tuple(sorted({TMP_PREFIX, os.path.realpath("/tmp").rstrip("/") + "/"}))
SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
KILLERS = {"kill", "pkill", "killall"}
SIMPLE_WRAPPERS = {"command", "builtin", "exec", "nohup", "setsid", "time"}
GIT_VALUE_OPTS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
    "--super-prefix",
    "--exec-path",
}
UNSAFE_EXP_RE = re.compile(r"[$`~{}]")
VAR_ASSIGN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")


def split_segments(cmd: str) -> list[str]:
    """Split a shell command into top-level segments (quote-aware)."""
    segs: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if quote == "'":
            buf.append(ch)
            if ch == "'":
                quote = None
            i += 1
        elif quote == '"':
            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(cmd[i + 1])
                i += 2
            else:
                buf.append(ch)
                if ch == '"':
                    quote = None
                i += 1
        else:
            if ch == "\\" and i + 1 < n:
                buf.append(ch)
                buf.append(cmd[i + 1])
                i += 2
            elif ch in ("'", '"'):
                quote = ch
                buf.append(ch)
                i += 1
            elif ch == "#" and (not buf or buf[-1].isspace()):
                while i < n and cmd[i] != "\n":
                    i += 1
            elif ch in ("\n", ";"):
                seg = "".join(buf).strip()
                if seg:
                    segs.append(seg)
                buf = []
                i += 1
            elif ch in ("&", "|"):
                if ch == "&" and buf and buf[-1] in (">", "<"):
                    buf.append(ch)
                    i += 1
                elif ch == "&" and i + 1 < n and cmd[i + 1] == ">":
                    buf.append("&>")
                    i += 2
                else:
                    seg = "".join(buf).strip()
                    if seg:
                        segs.append(seg)
                    buf = []
                    if i + 1 < n and cmd[i + 1] == ch:
                        i += 2
                    elif ch == "|" and i + 1 < n and cmd[i + 1] == "&":
                        i += 2
                    else:
                        i += 1
            else:
                buf.append(ch)
                i += 1
    seg = "".join(buf).strip()
    if seg:
        segs.append(seg)
    return segs


def peel_wrappers(argv: list[str]) -> list[str]:
    """Strip leading VAR=value assignments and benign command launchers.

    Note: `sudo` is intentionally NOT stripped so it is caught and blocked.
    """
    argv = list(argv)
    while argv:
        if VAR_ASSIGN_RE.fullmatch(argv[0]):
            argv.pop(0)
            continue
        base = os.path.basename(argv[0])
        if base in SIMPLE_WRAPPERS:
            argv.pop(0)
            while base in ("command", "exec") and argv and argv[0].startswith("-"):
                argv.pop(0)
            continue
        if base == "env":
            argv.pop(0)
            while argv:
                if argv[0] == "--":
                    argv.pop(0)
                    break
                if argv[0].startswith("-"):
                    opt = argv.pop(0)
                    if opt in ("-u", "-C", "-S", "--unset", "--chdir", "--split-string") and argv:
                        argv.pop(0)
                elif VAR_ASSIGN_RE.fullmatch(argv[0]):
                    argv.pop(0)
                else:
                    break
            continue
        if base in ("nice", "timeout", "ionice", "stdbuf"):
            argv.pop(0)
            while argv and argv[0].startswith("-"):
                opt = argv.pop(0)
                if opt in ("-n", "-s", "-k", "-c", "-i", "-o", "-e") and argv:
                    argv.pop(0)
            if base == "timeout" and argv:
                argv.pop(0)  # duration
            continue
        break
    return argv


def under_tmp(path: str, cwd: str = "") -> bool:
    """Return True iff `path` resolves strictly inside `/tmp/` (or `/private/tmp/` on macOS) without expansions or whole-/tmp globs."""
    if not path or UNSAFE_EXP_RE.search(path):
        return False
    target = path if os.path.isabs(path) or not cwd else os.path.join(cwd, path)
    real = os.path.realpath(target)
    matched_prefix = next((p for p in TMP_PREFIXES if real.startswith(p) and real != p.rstrip("/")), "")
    if not matched_prefix:
        return False
    # Never auto-allow wiping the entire /tmp root (e.g. `rm -rf /tmp/*`), which destroys tmux sockets.
    rel = real[len(matched_prefix):].strip("/")
    if not rel or rel in ("*", "**", "."):
        return False
    return True


def extract_substitutions(seg: str) -> list[str]:
    """Extract command substitutions `$(...)` and backticks outside single quotes."""
    found: list[str] = []
    i = 0
    n = len(seg)
    in_single = False
    in_double = False
    while i < n:
        ch = seg[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = not in_double
            i += 1
            continue
        if ch == "$" and i + 1 < n and seg[i + 1] == "(":
            # Scan balanced parentheses inside $(...)
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if seg[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if seg[j] == "(":
                    depth += 1
                elif seg[j] == ")":
                    depth -= 1
                j += 1
            if depth == 0:
                inner = seg[i + 2 : j - 1]
                if inner:
                    found.append(inner)
                i = j
                continue
        if ch == "`":
            j = i + 1
            while j < n and seg[j] != "`":
                if seg[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                j += 1
            if j < n:
                inner = seg[i + 1 : j]
                if inner:
                    found.append(inner)
                i = j + 1
                continue
        i += 1
    return found


def check_rm(
    argv: list[str],
    seg: str,
    cwd: str,
    unsafe_subst: bool,
) -> tuple[str, str, str]:
    """Classify an `rm` invocation as ('allow_tmp'|'block'|'approve', msg, key)."""
    flags = ""
    targets: list[str] = []
    end_opts = False
    for arg in argv[1:]:
        if not end_opts and arg == "--":
            end_opts = True
        elif not end_opts and arg.startswith("--"):
            if arg == "--recursive":
                flags += "r"
            elif arg == "--force":
                flags += "f"
        elif not end_opts and arg.startswith("-") and len(arg) > 1:
            flags += arg[1:]
        else:
            targets.append(arg)
    all_tmp = (not unsafe_subst) and bool(targets) and all(under_tmp(t, cwd) for t in targets)
    if all_tmp:
        return ("allow_tmp", "rm targets are all under /tmp", "tmp_rm")
    is_recursive = bool(re.search(r"[rR]", flags))
    is_force = "f" in flags
    if is_recursive and is_force:
        return ("block", "rm -rf outside /tmp is blocked by MOSS safety guard", "rm_rf")
    return ("approve", f"rm outside /tmp requires confirmation: {seg[:200]}", "rm_outside_tmp")


def check_git(argv: list[str]) -> tuple[str, str, str] | None:
    """Block `git push`, `git clean`, and `git reset --hard` (even with global flags)."""
    i = 1
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--":
            i += 1
            break
        if tok.startswith("-"):
            if tok in GIT_VALUE_OPTS and i + 1 < n:
                i += 2
            else:
                i += 1
        else:
            break
    if i >= n:
        return None
    sub = argv[i].lower()
    rest = argv[i + 1 :]
    if sub == "push":
        return ("block", "git push is blocked by MOSS safety guard", "git_push")
    if sub == "clean":
        return ("block", "git clean is blocked by MOSS safety guard", "git_clean")
    if sub == "reset":
        for a in rest:
            if a == "--":
                break
            if a.lower() in ("--hard", "--har", "--ha", "--h"):
                return ("block", "git reset --hard is blocked by MOSS safety guard", "git_reset_hard")
    return None


def inspect_command(cmd: str, cwd: str = "", depth: int = 0) -> tuple[list[tuple[str, str, str]], bool]:
    """Inspect a shell command.

    Returns ``(verdicts, all_tmp_rm)`` where each verdict is
    ``(action, message, rule_key)`` with ``action`` in ``{"block", "approve"}``,
    and ``all_tmp_rm`` is True when every segment is a safe `/tmp/`-only `rm`.
    """
    if depth > 4 or not cmd or not cmd.strip():
        return [], False

    verdicts: list[tuple[str, str, str]] = []
    segs = split_segments(cmd)
    if not segs:
        return [], False

    all_tmp_rm = True
    for seg in segs:
        substs = extract_substitutions(seg)
        unsafe_subst = bool(substs)
        try:
            argv = shlex.split(seg)
        except ValueError:
            all_tmp_rm = False
            if re.search(r"\bsudo\b", seg):
                verdicts.append(("block", "sudo is blocked by MOSS safety guard", "sudo"))
            elif re.search(r"\brm\b", seg):
                if re.search(r"-[^\s]*[rR][^\s]*f|-[^\s]*f[^\s]*[rR]", seg):
                    verdicts.append(("block", "unparsable rm -rf command blocked by MOSS safety guard", "rm_rf"))
                else:
                    verdicts.append(("approve", f"unparsable rm command requires confirmation: {seg[:200]}", "rm_outside_tmp"))
            elif re.search(r"\b(?:kill|pkill|killall)\b", seg):
                verdicts.append(("approve", f"process termination requires confirmation: {seg[:200]}", "kill_process"))
            continue

        argv = peel_wrappers(argv)
        if not argv:
            all_tmp_rm = False
            continue
        base = os.path.basename(argv[0])

        if base == "sudo":
            all_tmp_rm = False
            verdicts.append(("block", "sudo is blocked by MOSS safety guard", "sudo"))
        elif base == "rm":
            action, msg, key = check_rm(argv, seg, cwd, unsafe_subst)
            if action != "allow_tmp":
                all_tmp_rm = False
                verdicts.append((action, msg, key))
        elif base in KILLERS:
            all_tmp_rm = False
            verdicts.append(("approve", f"Process termination requires confirmation: {seg[:200]}", "kill_process"))
        elif base == "git":
            all_tmp_rm = False
            v = check_git(argv)
            if v:
                verdicts.append(v)
        elif base in SHELLS:
            all_tmp_rm = False
            idx = 1
            while idx < len(argv):
                a = argv[idx]
                if a == "--":
                    break
                if a.startswith("-") and not a.startswith("--"):
                    flags = a[1:]
                    if "c" in flags:
                        # `-o` before `c` (e.g. `-oc pipefail cmd`) consumes one extra arg
                        cmd_idx = idx + (2 if "o" in flags else 1)
                        if cmd_idx < len(argv):
                            sub_v, _ = inspect_command(argv[cmd_idx], cwd, depth + 1)
                            verdicts.extend(sub_v)
                        break
                    if flags.endswith("o") and idx + 1 < len(argv):
                        idx += 2
                        continue
                    idx += 1
                    continue
                if a.startswith("+"):
                    idx += 2 if a.endswith("o") and idx + 1 < len(argv) else 1
                    continue
                break
        else:
            all_tmp_rm = False

        if substs:
            all_tmp_rm = False
            for inner in substs:
                sub_v, _ = inspect_command(inner, cwd, depth + 1)
                verdicts.extend(sub_v)

    if verdicts:
        all_tmp_rm = False
    return verdicts, all_tmp_rm


def evaluate(cmd: str, cwd: str = "") -> tuple[str, str, str]:
    """Return top-level decision: ('block'|'approve'|'allow_tmp'|'noop', msg, key)."""
    verdicts, all_tmp_rm = inspect_command(cmd, cwd)
    for action, msg, key in verdicts:
        if action == "block":
            return ("block", msg, key)
    for action, msg, key in verdicts:
        if action == "approve":
            return ("approve", msg, key)
    if all_tmp_rm:
        return ("allow_tmp", "rm targets are all under /tmp", "tmp_rm")
    return ("noop", "", "")


def extract_command(data: dict[str, Any], harness: str) -> tuple[str, str]:
    """Extract (command, cwd) from harness-specific stdin JSON payload."""
    if harness == "agy":
        tool_call = data.get("toolCall") or {}
        args = tool_call.get("args") or {}
        cmd = args.get("CommandLine") or args.get("command") or ""
        if not cmd:
            tool_input = data.get("tool_input") or {}
            cmd = tool_input.get("command") or ""
        cwd = args.get("Cwd") or data.get("cwd") or ""
        return str(cmd), str(cwd)

    tool_input = data.get("tool_input") or {}
    cmd = tool_input.get("command") or ""
    cwd = tool_input.get("workdir") or data.get("cwd") or ""
    return str(cmd), str(cwd)


def format_output(harness: str, decision: str, msg: str, key: str) -> dict[str, Any] | None:
    """Format decision into the target harness's hook response JSON (or None for no stdout)."""
    if harness in ("claude", "codex"):
        if decision == "block":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": msg,
                }
            }
        if decision == "approve":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "ask",
                    "permissionDecisionReason": msg,
                }
            }
        if decision == "allow_tmp":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "permissionDecisionReason": msg,
                }
            }
        return None

    if harness == "agy":
        if decision == "block":
            return {"decision": "deny", "reason": msg}
        if decision == "allow_tmp":
            return {"decision": "allow", "reason": msg}
        # For approve and noop, return {} so AGY's own permissions.{allow,ask,deny} rules apply.
        return {}

    if harness == "hermes":
        if decision == "block":
            return {"action": "block", "message": msg}
        if decision == "approve":
            return {"action": "approve", "message": msg, "rule_key": key}
        return {}

    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MOSS cross-harness command safety guard")
    parser.add_argument(
        "--harness",
        choices=("claude", "codex", "agy", "hermes"),
        default="claude",
        help="Target harness hook protocol",
    )
    args = parser.parse_args(argv)

    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}

    cmd, cwd = extract_command(data, args.harness)
    decision, msg, key = evaluate(cmd, cwd)
    out = format_output(args.harness, decision, msg, key)
    if out is not None:
        print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
