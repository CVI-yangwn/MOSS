"""Delegation and supervision-loop persistence (SQLite) plus shared limits."""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any


logger = logging.getLogger("moss.services.orchestrator")

_DB_LOCK = threading.Lock()
_MAX_DIFF_CHARS = 12000
_VALID_MODES = {"auto", "confirm"}
_VALID_EDGE_TYPES = {"review", "handoff"}
_VALID_CONTEXT_MODES = {"none", "git_diff", "recent_messages", "both"}
_VERDICT_BLOCK_RE = re.compile(
    r"<MOSS_REVIEW_VERDICT>\s*([\s\S]*?)\s*</MOSS_REVIEW_VERDICT>",
    re.I,
)
_VERDICT_LINE_RE = re.compile(
    r"^\s*VERDICT\s*:\s*(APPROVE|REQUEST_CHANGES)\b",
    re.I | re.M,
)


def _db_path() -> Path:
    override = os.environ.get("MOSS_ORCHESTRATOR_DB", "").strip()
    if override:
        return Path(os.path.expanduser(override))
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / "persist" / "orchestrator.sqlite3"


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS delegations (
            id TEXT PRIMARY KEY,
            owner_user_id TEXT NOT NULL,
            owner_username TEXT NOT NULL DEFAULT '',
            parent_session_id TEXT NOT NULL,
            parent_harness TEXT NOT NULL,
            parent_pane_id TEXT NOT NULL DEFAULT '',
            child_session_id TEXT NOT NULL,
            child_harness TEXT NOT NULL,
            child_pane_id TEXT NOT NULL DEFAULT '',
            child_tmux TEXT NOT NULL DEFAULT '',
            cwd TEXT NOT NULL DEFAULT '',
            task_prompt TEXT NOT NULL,
            context_mode TEXT NOT NULL DEFAULT 'git_diff',
            auto_report_back INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'running',
            child_cursor INTEGER NOT NULL DEFAULT 0,
            result_summary TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            completed_at REAL
        );
        CREATE TABLE IF NOT EXISTS supervision_loops (
            id TEXT PRIMARY KEY,
            owner_user_id TEXT NOT NULL,
            owner_username TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            cwd TEXT NOT NULL DEFAULT '',
            builder_harness TEXT NOT NULL,
            builder_session_id TEXT NOT NULL,
            builder_pane_id TEXT NOT NULL DEFAULT '',
            builder_tmux TEXT NOT NULL DEFAULT '',
            reviewer_harness TEXT NOT NULL,
            reviewer_session_id TEXT NOT NULL,
            reviewer_pane_id TEXT NOT NULL DEFAULT '',
            reviewer_tmux TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'confirm',
            max_rounds INTEGER NOT NULL DEFAULT 3,
            require_diff INTEGER NOT NULL DEFAULT 1,
            current_round INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT 'watching',
            last_diff_hash TEXT NOT NULL DEFAULT '',
            last_builder_cursor INTEGER NOT NULL DEFAULT 0,
            last_reviewer_cursor INTEGER NOT NULL DEFAULT 0,
            pending_review_json TEXT NOT NULL DEFAULT '{}',
            rounds_json TEXT NOT NULL DEFAULT '[]',
            instructions TEXT NOT NULL DEFAULT '',
            recheck_pending INTEGER NOT NULL DEFAULT 0,
            edge_type TEXT NOT NULL DEFAULT 'review',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(supervision_loops)").fetchall()}
    if "instructions" not in cols:
        conn.execute("ALTER TABLE supervision_loops ADD COLUMN instructions TEXT NOT NULL DEFAULT ''")
    if "recheck_pending" not in cols:
        conn.execute("ALTER TABLE supervision_loops ADD COLUMN recheck_pending INTEGER NOT NULL DEFAULT 0")
    if "edge_type" not in cols:
        conn.execute("ALTER TABLE supervision_loops ADD COLUMN edge_type TEXT NOT NULL DEFAULT 'review'")
    return conn


def _row_to_delegation(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "ownerUserId": row["owner_user_id"],
        "ownerUsername": row["owner_username"],
        "parentSessionId": row["parent_session_id"],
        "parentHarness": row["parent_harness"],
        "parentPaneId": row["parent_pane_id"],
        "childSessionId": row["child_session_id"],
        "childHarness": row["child_harness"],
        "childPaneId": row["child_pane_id"],
        "childTmux": row["child_tmux"],
        "cwd": row["cwd"],
        "taskPrompt": row["task_prompt"],
        "contextMode": row["context_mode"],
        "autoReportBack": bool(row["auto_report_back"]),
        "status": row["status"],
        "childCursor": int(row["child_cursor"] or 0),
        "resultSummary": row["result_summary"],
        "error": row["error"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "completedAt": row["completed_at"],
    }


def _row_to_loop(row: sqlite3.Row) -> dict[str, Any]:
    try:
        pending = json.loads(row["pending_review_json"] or "{}")
    except ValueError:
        pending = {}
    try:
        rounds = json.loads(row["rounds_json"] or "[]")
    except ValueError:
        rounds = []
    return {
        "id": row["id"],
        "ownerUserId": row["owner_user_id"],
        "ownerUsername": row["owner_username"],
        "name": row["name"],
        "cwd": row["cwd"],
        "builder": {
            "harness": row["builder_harness"],
            "sessionId": row["builder_session_id"],
            "tmuxPaneId": row["builder_pane_id"],
            "tmuxSession": row["builder_tmux"],
        },
        "reviewer": {
            "harness": row["reviewer_harness"],
            "sessionId": row["reviewer_session_id"],
            "tmuxPaneId": row["reviewer_pane_id"],
            "tmuxSession": row["reviewer_tmux"],
        },
        "mode": row["mode"],
        "edgeType": (row["edge_type"] if "edge_type" in row.keys() and row["edge_type"] else "review"),
        "maxRounds": int(row["max_rounds"] or 3),
        "requireDiff": bool(row["require_diff"]),
        "instructions": row["instructions"] or "",
        "currentRound": int(row["current_round"] or 0),
        "state": row["state"],
        "recheckPending": bool(row["recheck_pending"]) if "recheck_pending" in row.keys() else False,
        "lastDiffHash": row["last_diff_hash"],
        "lastBuilderCursor": int(row["last_builder_cursor"] or 0),
        "lastReviewerCursor": int(row["last_reviewer_cursor"] or 0),
        "pendingReview": pending if isinstance(pending, dict) and pending else None,
        "rounds": rounds if isinstance(rounds, list) else [],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }
