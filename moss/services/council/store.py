"""Council persistence, locks, reply cursors, limits and git helpers."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import threading
import time
from typing import Any

from ..orchestrator import _DB_LOCK, _connect, _resolve_live_anchor_sid, _session_history_snapshot
from .tags import extract_tagged_json


_COUNCIL_LOCKS: dict[str, threading.Lock] = {}
_COUNCIL_LOCKS_GUARD = threading.Lock()


def _get_council_lock(council_id: str) -> threading.Lock:
    with _COUNCIL_LOCKS_GUARD:
        lock = _COUNCIL_LOCKS.get(council_id)
        if lock is None:
            lock = threading.Lock()
            _COUNCIL_LOCKS[council_id] = lock
        return lock


def _reply_fp(text: str) -> str:
    raw = (text or "").strip()
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16] if raw else ""


def _get_history_cursor(session_id: str, harness: str) -> int:
    total, _ = _session_history_snapshot(session_id, harness)
    return int(total or 0)


def _get_history_anchor(session_id: str, harness: str) -> tuple[int, str]:
    """Capture both message count and pre-send assistant reply fingerprint."""
    total, reply = _session_history_snapshot(session_id, harness)
    return int(total or 0), (_reply_fp(reply) or "__EMPTY__")


def _expected_tag_for_state(state: str) -> str:
    return {
        "planning": "MOSS_COUNCIL_PLAN",
        "debating_stances": "MOSS_MEMBER_STANCE",
        "synthesizing": "MOSS_COUNCIL_PROPOSAL",
        "challenging": "MOSS_MEMBER_CHALLENGE",
        "merging": "MOSS_MERGE_RESULT",
        "verifying_merge": "MOSS_MERGE_AUDIT",
    }.get(state, "")


def _extract_last_assistant_reply(
    session_id: str,
    harness: str,
    prev_cursor: int,
    *,
    prev_fp: str = "",
    expected_tag: str = "",
    require_tag: bool = False,
) -> tuple[str, int]:
    total, reply = _session_history_snapshot(session_id, harness)
    total_int = int(total or 0)
    if not reply:
        return "", total_int
    cur_fp = _reply_fp(reply)
    is_new = False
    if total_int > prev_cursor:
        is_new = True
    elif prev_fp and cur_fp and cur_fp != prev_fp:
        # Essential for long-lived sessions (>= 40 messages) where get_agent_history(limit=40)
        # returns 40 before and after the new assistant reply.
        is_new = True
    elif not prev_fp and prev_cursor >= 40 and expected_tag and extract_tagged_json(reply, expected_tag) is not None:
        # Legacy recovery for councils dispatched before replyFp tracking was persisted.
        is_new = True
    if not is_new:
        return "", total_int
    if require_tag and expected_tag and extract_tagged_json(reply, expected_tag) is None:
        return "", total_int
    return reply, total_int


def _resolve_live_session_id(session_id: str, harness: str, pane_id: str = "", tmux_session: str = "") -> str:
    return _resolve_live_anchor_sid(session_id, harness, pane_id, tmux_session)

logger = logging.getLogger("moss.services.merge_council")

_VALID_DEADLOCK_POLICIES = {"human_tiebreak", "mediator_tiebreak"}
_TERMINAL_COUNCIL_STATES = frozenset({"draft", "paused", "awaiting_human", "completed", "completed_unverified", "failed"})
_ACTIVE_COUNCIL_STATES = ("planning", "debating_stances", "synthesizing", "challenging", "merging", "consulting", "verifying_merge")
_MAX_MEMBER_DIFF_CHARS = 16000
_MAX_CLUSTER_DIFF_CHARS = 16000
_MAX_MEMBER_STAT_CHARS = 6000
_MAX_PER_MEMBER_PAYLOAD_CHARS = 40000
_MAX_MERGE_TREE_CHARS = 6000
_MAX_CONTRACT_SUMMARY_CHARS = 360
_MAX_REOPENS = 2
_MAX_PHASE3_CONSULTATIONS = 1
_MAX_POST_MERGE_AUDITS = 1
_MAX_AUDIT_EVENTS = 60


def _ensure_tables() -> None:
    with _DB_LOCK, _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS merge_councils (
                id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL,
                owner_username TEXT NOT NULL DEFAULT '',
                name TEXT NOT NULL DEFAULT 'Merge Council',
                mediator_json TEXT NOT NULL DEFAULT '{}',
                members_json TEXT NOT NULL DEFAULT '[]',
                deadlock_policy TEXT NOT NULL DEFAULT 'human_tiebreak',
                max_rounds INTEGER NOT NULL DEFAULT 3,
                author_verify INTEGER NOT NULL DEFAULT 1,
                instructions TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'draft',
                context_json TEXT NOT NULL DEFAULT '{}',
                plan_json TEXT NOT NULL DEFAULT '{}',
                active_cluster_id TEXT NOT NULL DEFAULT '',
                current_round INTEGER NOT NULL DEFAULT 0,
                reopen_count INTEGER NOT NULL DEFAULT 0,
                consultation_count INTEGER NOT NULL DEFAULT 0,
                audit_count INTEGER NOT NULL DEFAULT 0,
                mediator_cursor INTEGER NOT NULL DEFAULT 0,
                pending_members_json TEXT NOT NULL DEFAULT '{}',
                cluster_state_json TEXT NOT NULL DEFAULT '{}',
                ledger_json TEXT NOT NULL DEFAULT '[]',
                deadlock_json TEXT NOT NULL DEFAULT '{}',
                merge_result_json TEXT NOT NULL DEFAULT '{}',
                events_json TEXT NOT NULL DEFAULT '[]',
                last_error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(merge_councils)").fetchall()}
        if "author_verify" not in cols:
            conn.execute("ALTER TABLE merge_councils ADD COLUMN author_verify INTEGER NOT NULL DEFAULT 1")
        if "audit_count" not in cols:
            conn.execute("ALTER TABLE merge_councils ADD COLUMN audit_count INTEGER NOT NULL DEFAULT 0")


def _loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        val = json.loads(raw)
        return val if isinstance(val, type(default)) else default
    except ValueError:
        return default


def _row_to_council(row) -> dict[str, Any]:
    keys = set(row.keys())
    author_verify_raw = row["author_verify"] if "author_verify" in keys and row["author_verify"] is not None else 1
    audit_count_raw = row["audit_count"] if "audit_count" in keys and row["audit_count"] is not None else 0
    return {
        "id": row["id"],
        "ownerUserId": row["owner_user_id"],
        "ownerUsername": row["owner_username"],
        "name": row["name"],
        "mediator": _loads(row["mediator_json"], {}),
        "members": _loads(row["members_json"], []),
        "deadlockPolicy": row["deadlock_policy"] or "human_tiebreak",
        "maxRounds": int(row["max_rounds"] or 3),
        "authorVerify": bool(int(author_verify_raw)),
        "instructions": row["instructions"] or "",
        "state": row["state"] or "draft",
        "context": _loads(row["context_json"], {}),
        "plan": _loads(row["plan_json"], {}),
        "activeClusterId": row["active_cluster_id"] or "",
        "currentRound": int(row["current_round"] or 0),
        "reopenCount": int(row["reopen_count"] or 0),
        "consultationCount": int(row["consultation_count"] or 0),
        "auditCount": int(audit_count_raw),
        "mediatorCursor": int(row["mediator_cursor"] or 0),
        "pendingMembers": _loads(row["pending_members_json"], {}),
        "clusterState": _loads(row["cluster_state_json"], {}),
        "ledger": _loads(row["ledger_json"], []),
        "deadlock": _loads(row["deadlock_json"], {}),
        "mergeResult": _loads(row["merge_result_json"], {}),
        "events": _loads(row["events_json"], []),
        "lastError": row["last_error"] or "",
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }


def _append_event(events: list[dict], kind: str, message: str) -> list[dict]:
    out = list(events or [])
    out.append({"at": time.time(), "kind": kind, "message": message[:400]})
    return out[-_MAX_AUDIT_EVENTS:]


def _git_run(cwd: str, args: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _git_status_fingerprint(cwd: str) -> tuple[str, str]:
    """Return (short_status_text, sha256_prefix) for read-only mutation checks."""
    if not cwd or not os.path.isdir(cwd):
        return "", ""
    rc, status_out, _ = _git_run(cwd, ["status", "--porcelain"], timeout=5.0)
    if rc != 0:
        return "", ""
    rc2, diff_out, _ = _git_run(cwd, ["diff", "--stat", "--no-color"], timeout=5.0)
    raw = status_out + ("\n" + diff_out if rc2 == 0 else "")
    fp = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
    return status_out.strip(), fp
