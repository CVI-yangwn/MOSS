"""Git diff context and session turn/history snapshots."""

from __future__ import annotations

import hashlib
import os
import subprocess
from typing import Any

from .store import _MAX_DIFF_CHARS, logger


def collect_git_context(cwd: str) -> dict[str, Any]:
    """Capture compact git status, diff, HEAD commit fallback, and a deterministic sha256 fingerprint."""
    if not cwd or not os.path.isdir(cwd):
        return {"status": "", "diff": "", "diffHash": "", "hasChanges": False, "headSha": "", "commitStatus": "", "commitDiff": ""}
    try:
        status_proc = subprocess.run(
            ["git", "-C", cwd, "status", "--short"],
            capture_output=True, text=True, timeout=5,
        )
        if status_proc.returncode != 0:
            return {"status": "", "diff": "", "diffHash": "", "hasChanges": False, "headSha": "", "commitStatus": "", "commitDiff": ""}
        status_text = (status_proc.stdout or "").strip()
        head_proc = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--short=12", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        head_sha = (head_proc.stdout or "").strip() if head_proc.returncode == 0 else ""
        diff_proc = subprocess.run(
            ["git", "-C", cwd, "diff", "--no-color"],
            capture_output=True, text=True, timeout=8,
        )
        staged_proc = subprocess.run(
            ["git", "-C", cwd, "diff", "--cached", "--no-color"],
            capture_output=True, text=True, timeout=8,
        )
        if diff_proc.returncode != 0 or staged_proc.returncode != 0:
            err_msg = (diff_proc.stderr or staged_proc.stderr or "git diff failed").strip()[:200]
            logger.warning("collect_git_context diff failed in %s: %s", cwd, err_msg)
            return {
                "status": status_text,
                "diff": "",
                "diffHash": "",
                "hasChanges": bool(status_text),
                "headSha": head_sha,
                "commitStatus": "",
                "commitDiff": "",
                "error": err_msg,
            }
        combined = "\n".join(
            part for part in ((staged_proc.stdout or "").strip(), (diff_proc.stdout or "").strip()) if part
        )
        raw_for_hash = (status_text + "\n" + combined).strip()
        if raw_for_hash:
            hash_input = f"{head_sha}\n{raw_for_hash}" if head_sha else raw_for_hash
            diff_hash = hashlib.sha256(hash_input.encode("utf-8", errors="replace")).hexdigest()[:16]
        elif head_sha:
            diff_hash = hashlib.sha256(f"HEAD:{head_sha}".encode("utf-8", errors="replace")).hexdigest()[:16]
        else:
            diff_hash = ""
        if len(combined) > _MAX_DIFF_CHARS:
            combined = combined[:_MAX_DIFF_CHARS] + f"\n... [diff truncated at {_MAX_DIFF_CHARS} chars]"
        commit_status = ""
        commit_diff = ""
        if not raw_for_hash and head_sha:
            log_proc = subprocess.run(
                ["git", "-C", cwd, "log", "-1", "--oneline"],
                capture_output=True, text=True, timeout=5,
            )
            commit_status = (log_proc.stdout or "").strip() if log_proc.returncode == 0 else f"HEAD {head_sha}"
            show_proc = subprocess.run(
                ["git", "-C", cwd, "show", "--no-color", "--stat", "--patch", "-n", "1", "HEAD"],
                capture_output=True, text=True, timeout=8,
            )
            commit_diff = (show_proc.stdout or "").strip() if show_proc.returncode == 0 else ""
            if len(commit_diff) > _MAX_DIFF_CHARS:
                commit_diff = commit_diff[:_MAX_DIFF_CHARS] + f"\n... [commit diff truncated at {_MAX_DIFF_CHARS} chars]"
        return {
            "status": status_text,
            "diff": combined,
            "diffHash": diff_hash,
            "hasChanges": bool(raw_for_hash),
            "headSha": head_sha,
            "commitStatus": commit_status,
            "commitDiff": commit_diff,
        }
    except (OSError, subprocess.SubprocessError):
        return {"status": "", "diff": "", "diffHash": "", "hasChanges": False, "headSha": "", "commitStatus": "", "commitDiff": ""}


def _message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        texts = [
            str(p.get("text") or "").strip()
            for p in content
            if isinstance(p, dict) and p.get("type") in {"text", "input_text", "output_text"}
        ]
        joined = "\n".join(t for t in texts if t).strip()
        if joined:
            return joined
    parts = msg.get("parts") or []
    if not isinstance(parts, list):
        return ""
    texts = [str(p.get("text") or "").strip() for p in parts if isinstance(p, dict) and p.get("type") == "text"]
    return "\n".join(t for t in texts if t).strip()


def _session_turn_snapshot(session_id: str, harness: str) -> tuple[int, str, str]:
    """Return (total_or_count, latest_user_prompt, latest_assistant_reply) skipping raw tool outputs."""
    from ..agents.history import get_agent_history

    history = get_agent_history(session_id, 40, 0, harness or None)
    if not isinstance(history, dict) or not history.get("success"):
        return 0, "", ""
    messages = history.get("messages") or []
    if not isinstance(messages, list):
        return 0, "", ""
    reply = ""
    user_prompt = ""
    for msg in reversed(messages):
        if not isinstance(msg, dict) or msg.get("isToolOutput"):
            continue
        role = msg.get("role")
        if not reply and role == "assistant":
            text = _message_text(msg)
            if text:
                reply = text
        elif not user_prompt and role == "user":
            text = _message_text(msg)
            if text:
                user_prompt = text
        if reply and user_prompt:
            break
    raw_total = history.get("total") or history.get("totalMessages") or history.get("messageCount")
    try:
        total = int(raw_total) if raw_total is not None else len(messages)
    except (TypeError, ValueError):
        total = len(messages)
    return max(total, len(messages)), user_prompt, reply


def _session_history_snapshot(session_id: str, harness: str) -> tuple[int, str]:
    """Return (total_or_count, latest_assistant_reply) skipping raw tool outputs."""
    total, _, reply = _session_turn_snapshot(session_id, harness)
    return total, reply


def _reply_fingerprint(text: str) -> str:
    raw = (text or "").strip()
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16] if raw else ""
