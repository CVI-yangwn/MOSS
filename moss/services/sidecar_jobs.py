"""Durable owner-scoped inter-session message store.

Backed by SQLite (`persist/sidecar_jobs.sqlite3`) so existing `moss_messages`
history survives seamlessly across restarts.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any


_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_DB_PATH = os.environ.get("MOSS_SIDECAR_DB_PATH", os.path.join(_ROOT, "persist", "sidecar_jobs.sqlite3"))
_LOCK = threading.RLock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(_DB_PATH), exist_ok=True)
    conn = sqlite3.connect(_DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_store() -> None:
    with _LOCK, _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS moss_messages (
              message_id TEXT PRIMARY KEY,
              request_id TEXT NOT NULL,
              owner_id TEXT NOT NULL,
              sender_session_id TEXT NOT NULL DEFAULT '',
              recipient_session_id TEXT NOT NULL DEFAULT '',
              reply_to TEXT NOT NULL DEFAULT '',
              body TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'delivered',
              created_at TEXT NOT NULL,
              read_at TEXT NOT NULL DEFAULT '',
              completed_at TEXT NOT NULL DEFAULT '',
              result TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_moss_messages_owner ON moss_messages(owner_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_moss_messages_reply ON moss_messages(reply_to, created_at);
            """
        )
        message_columns = {row[1] for row in conn.execute("PRAGMA table_info(moss_messages)")}
        if "completed_at" not in message_columns:
            conn.execute("ALTER TABLE moss_messages ADD COLUMN completed_at TEXT NOT NULL DEFAULT ''")
        if "result" not in message_columns:
            conn.execute("ALTER TABLE moss_messages ADD COLUMN result TEXT NOT NULL DEFAULT ''")


def add_message(*, owner_id: str, request_id: str, sender_session_id: str,
                recipient_session_id: str, body: str, reply_to: str = "",
                status: str = "delivered") -> dict[str, Any]:
    init_store()
    item = {
        "message_id": "msg_" + uuid.uuid4().hex[:20],
        "request_id": request_id or "",
        "owner_id": owner_id,
        "sender_session_id": sender_session_id or "",
        "recipient_session_id": recipient_session_id or "",
        "reply_to": reply_to or "",
        "body": body or "",
        "status": status or "delivered",
        "created_at": _now(),
        "read_at": "",
        "completed_at": "",
        "result": "",
    }
    with _LOCK, _connect() as conn:
        conn.execute(
            "INSERT INTO moss_messages (message_id,request_id,owner_id,sender_session_id,recipient_session_id,reply_to,body,status,created_at,read_at,completed_at,result) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            list(item.values()),
        )
    return item


def complete_latest_message(recipient_session_id: str, result: str = "", *, status: str = "done") -> dict[str, Any] | None:
    """Atomically complete the newest outstanding command for a session.

    Matches 'working' AND 'waiting': a command can go busy -> waiting_for_input
    -> idle without ever being observed 'busy' again in between (the pi bug -
    a message sat in 'waiting' with no later 'busy' tick to hand it back to
    complete_latest_message via mark_latest_message_working). Without 'waiting'
    here, that row never matches and stays stuck forever, showing up in the
    mailbox as a permanently unfinished command that looks like a dropped send.
    """
    init_store()
    now = _now()
    with _LOCK, _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM moss_messages WHERE recipient_session_id=? "
            "AND status IN ('working','waiting') ORDER BY rowid ASC LIMIT 1",
            (recipient_session_id,),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE moss_messages SET status=?, completed_at=?, result=? WHERE message_id=?",
            (status, now, (result or "")[:20_000], row["message_id"]),
        )
        completed = conn.execute("SELECT * FROM moss_messages WHERE message_id=?", (row["message_id"],)).fetchone()
    return dict(completed) if completed else None


def mark_latest_message_working(recipient_session_id: str) -> dict[str, Any] | None:
    """Bind an observed busy turn to the oldest command awaiting execution."""
    init_store()
    with _LOCK, _connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT message_id FROM moss_messages WHERE recipient_session_id=? "
            "AND status IN ('delivered','queued') ORDER BY rowid ASC LIMIT 1",
            (recipient_session_id,),
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE moss_messages SET status='working' WHERE message_id=?", (row["message_id"],))
        current = conn.execute("SELECT * FROM moss_messages WHERE message_id=?", (row["message_id"],)).fetchone()
    return dict(current) if current else None


def list_messages(owner_id: str, *, reply_to: str = "", unread_only: bool = False, limit: int = 50) -> list[dict[str, Any]]:
    init_store()
    where = "owner_id = ?"
    params: list[Any] = [owner_id]
    if reply_to:
        where += " AND reply_to = ?"
        params.append(reply_to)
    if unread_only:
        where += " AND read_at = ''"
    params.append(max(1, min(200, limit)))
    with _LOCK, _connect() as conn:
        rows = conn.execute(f"SELECT * FROM moss_messages WHERE {where} ORDER BY created_at DESC LIMIT ?", params).fetchall()
    return [dict(row) for row in rows]


def mark_message_read(message_id: str, owner_id: str) -> dict[str, Any] | None:
    init_store()
    with _LOCK, _connect() as conn:
        conn.execute("UPDATE moss_messages SET read_at = ? WHERE message_id = ? AND owner_id = ?", (_now(), message_id, owner_id))
        row = conn.execute("SELECT * FROM moss_messages WHERE message_id = ? AND owner_id = ?", (message_id, owner_id)).fetchone()
    return dict(row) if row else None
