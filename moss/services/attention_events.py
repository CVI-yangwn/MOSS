"""Durable event ledger and rebuildable Attention projection."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from typing import Any


_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_DB_PATH = os.environ.get("MOSS_ATTENTION_DB_PATH", os.path.join(_ROOT, "persist", "attention.sqlite3"))
_LOCK = threading.RLock()
PROJECTOR_VERSION = 1
EVENT_SCHEMA_VERSION = 1

REASONS = {"permission", "waiting_user", "failed", "succeeded_unread", "sidecar_unread"}
EVIDENCE_LEVELS = {"confirmed", "observed", "reported", "unknown"}
SEVERITY = {"permission": 50, "waiting_user": 40, "failed": 30, "sidecar_unread": 20, "succeeded_unread": 10}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(_DB_PATH), exist_ok=True)
    conn = sqlite3.connect(_DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_store() -> None:
    with _LOCK, _connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS attention_events (
              event_id TEXT PRIMARY KEY,
              owner_id TEXT NOT NULL,
              source TEXT NOT NULL,
              source_event_id TEXT NOT NULL,
              source_seq INTEGER,
              event_type TEXT NOT NULL,
              reason TEXT NOT NULL,
              evidence_level TEXT NOT NULL,
              global_session_id TEXT NOT NULL DEFAULT '',
              session_id TEXT NOT NULL DEFAULT '',
              run_id TEXT NOT NULL DEFAULT '',
              title TEXT NOT NULL DEFAULT '',
              summary TEXT NOT NULL DEFAULT '',
              occurred_at TEXT NOT NULL,
              payload_json TEXT NOT NULL DEFAULT '{}',
              schema_version INTEGER NOT NULL DEFAULT 1,
              adapter_version TEXT NOT NULL DEFAULT '',
              causation_id TEXT NOT NULL DEFAULT '',
              correlation_id TEXT NOT NULL DEFAULT '',
              observed_at TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL,
              UNIQUE(owner_id, source, source_event_id)
            );
            CREATE INDEX IF NOT EXISTS idx_attention_events_owner
              ON attention_events(owner_id, occurred_at, event_id);
            CREATE TABLE IF NOT EXISTS attention_item_state (
              owner_id TEXT NOT NULL,
              event_id TEXT NOT NULL,
              read_at TEXT NOT NULL DEFAULT '',
              resolved_at TEXT NOT NULL DEFAULT '',
              snoozed_until TEXT NOT NULL DEFAULT '',
              updated_at TEXT NOT NULL,
              PRIMARY KEY(owner_id, event_id),
              FOREIGN KEY(event_id) REFERENCES attention_events(event_id)
            );
            CREATE TABLE IF NOT EXISTS attention_projection_meta (
              owner_id TEXT PRIMARY KEY,
              projector_version INTEGER NOT NULL,
              rebuilt_at TEXT NOT NULL
            );
            """
        )
        event_columns = {row[1] for row in conn.execute("PRAGMA table_info(attention_events)")}
        migrations = {
            "schema_version": "INTEGER NOT NULL DEFAULT 1",
            "adapter_version": "TEXT NOT NULL DEFAULT ''",
            "causation_id": "TEXT NOT NULL DEFAULT ''",
            "correlation_id": "TEXT NOT NULL DEFAULT ''",
            "observed_at": "TEXT NOT NULL DEFAULT ''",
        }
        for column, definition in migrations.items():
            if column not in event_columns:
                conn.execute(f"ALTER TABLE attention_events ADD COLUMN {column} {definition}")


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    raw = item.pop("payload_json", "{}")
    try:
        item["payload"] = json.loads(raw)
    except json.JSONDecodeError:
        item["payload"] = {}
    item["source_gap"] = bool(item.get("source_gap"))
    return item


def append_event(
    *, owner_id: str, source: str, source_event_id: str, event_type: str,
    reason: str, evidence_level: str, global_session_id: str = "",
    session_id: str = "", run_id: str = "", title: str = "", summary: str = "",
    occurred_at: str = "", source_seq: int | None = None,
    payload: dict[str, Any] | None = None, adapter_version: str = "",
    causation_id: str = "", correlation_id: str = "", observed_at: str = "",
) -> tuple[dict[str, Any], bool]:
    """Append one immutable event, returning (event, created)."""
    if reason not in REASONS:
        raise ValueError(f"unsupported attention reason: {reason}")
    if evidence_level not in EVIDENCE_LEVELS:
        raise ValueError(f"unsupported evidence level: {evidence_level}")
    if not owner_id or not source or not source_event_id or not event_type:
        raise ValueError("owner_id, source, source_event_id and event_type are required")
    if len(title) > 500 or len(summary) > 20_000:
        raise ValueError("attention title or summary is too large")
    payload_json = json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":"))
    if len(payload_json.encode("utf-8")) > 100_000:
        raise ValueError("attention payload is too large")
    now = _now()
    event = {
        "event_id": "attn_" + uuid.uuid4().hex,
        "owner_id": owner_id,
        "source": source,
        "source_event_id": source_event_id,
        "source_seq": source_seq,
        "event_type": event_type,
        "reason": reason,
        "evidence_level": evidence_level,
        "global_session_id": global_session_id,
        "session_id": session_id,
        "run_id": run_id,
        "title": title,
        "summary": summary,
        "occurred_at": occurred_at or now,
        "payload_json": payload_json,
        "schema_version": EVENT_SCHEMA_VERSION,
        "adapter_version": adapter_version,
        "causation_id": causation_id,
        "correlation_id": correlation_id,
        "observed_at": observed_at or now,
        "created_at": now,
    }
    init_store()
    with _LOCK, _connect() as conn:
        columns = ",".join(event)
        placeholders = ",".join("?" for _ in event)
        cursor = conn.execute(
            f"INSERT OR IGNORE INTO attention_events ({columns}) VALUES ({placeholders})",
            list(event.values()),
        )
        created = cursor.rowcount == 1
        row = conn.execute(
            "SELECT * FROM attention_events WHERE owner_id=? AND source=? AND source_event_id=?",
            (owner_id, source, source_event_id),
        ).fetchone()
    return _decode(row), created


def list_attention(
    owner_id: str, *, include_read: bool = False, include_resolved: bool = False,
    include_snoozed: bool = False, session_id: str = "", limit: int = 100,
    now: str = "",
) -> dict[str, Any]:
    init_store()
    now = now or _now()
    clauses = ["e.owner_id = ?"]
    params: list[Any] = [owner_id]
    if not include_read:
        clauses.append("(COALESCE(s.read_at, '') = '' OR e.reason IN ('permission','waiting_user','failed'))")
    if not include_resolved:
        clauses.append("COALESCE(s.resolved_at, '') = ''")
    if not include_snoozed:
        clauses.append("(COALESCE(s.snoozed_until, '') = '' OR s.snoozed_until <= ?)")
        params.append(now)
    if session_id:
        clauses.append("(e.session_id = ? OR e.global_session_id = ?)")
        params.extend([session_id, session_id])
    params.append(max(1, min(500, limit)))
    severity_case = "CASE e.reason " + " ".join(f"WHEN '{key}' THEN {value}" for key, value in SEVERITY.items()) + " ELSE 0 END"
    query = f"""
      SELECT e.*, {severity_case} AS priority, COALESCE(s.read_at, '') AS read_at,
             COALESCE(s.resolved_at, '') AS resolved_at,
             COALESCE(s.snoozed_until, '') AS snoozed_until,
             CASE WHEN e.source_seq IS NOT NULL AND e.source_seq > 1 AND NOT EXISTS (
               SELECT 1 FROM attention_events p
               WHERE p.owner_id=e.owner_id AND p.source=e.source AND p.source_seq=e.source_seq-1
             ) THEN 1 ELSE 0 END AS source_gap
      FROM attention_events e
      LEFT JOIN attention_item_state s ON s.owner_id=e.owner_id AND s.event_id=e.event_id
      WHERE {' AND '.join(clauses)}
      ORDER BY {severity_case} DESC, e.occurred_at ASC, e.event_id ASC
      LIMIT ?
    """
    with _LOCK, _connect() as conn:
        rows = conn.execute(query, params).fetchall()
        meta = conn.execute(
            "SELECT projector_version, rebuilt_at FROM attention_projection_meta WHERE owner_id=?",
            (owner_id,),
        ).fetchone()
    return {
        "items": [_decode(row) for row in rows],
        "projectorVersion": int(meta["projector_version"]) if meta else PROJECTOR_VERSION,
        "eventSchemaVersion": EVENT_SCHEMA_VERSION,
        "gapCount": sum(1 for row in rows if row["source_gap"]),
        "rebuiltAt": meta["rebuilt_at"] if meta else "",
    }


def set_item_state(
    owner_id: str, event_id: str, *, read: bool | None = None,
    resolved: bool | None = None, snoozed_until: str | None = None,
) -> dict[str, Any] | None:
    init_store()
    now = _now()
    with _LOCK, _connect() as conn:
        exists = conn.execute(
            "SELECT 1 FROM attention_events WHERE owner_id=? AND event_id=?", (owner_id, event_id)
        ).fetchone()
        if not exists:
            return None
        conn.execute(
            "INSERT OR IGNORE INTO attention_item_state(owner_id,event_id,updated_at) VALUES(?,?,?)",
            (owner_id, event_id, now),
        )
        fields: list[str] = []
        values: list[Any] = []
        if read is not None:
            fields.append("read_at=?")
            values.append(now if read else "")
        if resolved is not None:
            fields.append("resolved_at=?")
            values.append(now if resolved else "")
        if snoozed_until is not None:
            fields.append("snoozed_until=?")
            values.append(snoozed_until)
        fields.append("updated_at=?")
        values.append(now)
        values.extend([owner_id, event_id])
        conn.execute(
            f"UPDATE attention_item_state SET {','.join(fields)} WHERE owner_id=? AND event_id=?", values
        )
        row = conn.execute(
            "SELECT * FROM attention_item_state WHERE owner_id=? AND event_id=?", (owner_id, event_id)
        ).fetchone()
    return dict(row)


def resolve_session_events(
    owner_id: str, *, source: str, event_type: str, session_id: str,
) -> int:
    """Resolve all unresolved events of one type for a session (superseded batch)."""
    init_store()
    now = _now()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT e.event_id FROM attention_events e "
            "LEFT JOIN attention_item_state s ON s.owner_id=e.owner_id AND s.event_id=e.event_id "
            "WHERE e.owner_id=? AND e.source=? AND e.event_type=? AND e.session_id=? "
            "AND COALESCE(s.resolved_at, '')=''",
            (owner_id, source, event_type, session_id),
        ).fetchall()
        for row in rows:
            conn.execute(
                "INSERT OR IGNORE INTO attention_item_state(owner_id,event_id,updated_at) VALUES(?,?,?)",
                (owner_id, row["event_id"], now),
            )
            conn.execute(
                "UPDATE attention_item_state SET resolved_at=?, updated_at=? WHERE owner_id=? AND event_id=?",
                (now, now, owner_id, row["event_id"]),
            )
    return len(rows)


def unresolved_events(source: str) -> list[dict[str, Any]]:
    """All still-unresolved events of one source, across owners."""
    init_store()
    with _LOCK, _connect() as conn:
        rows = conn.execute(
            "SELECT e.*, COALESCE(s.resolved_at, '') AS resolved_at "
            "FROM attention_events e "
            "LEFT JOIN attention_item_state s ON s.owner_id=e.owner_id AND s.event_id=e.event_id "
            "WHERE e.source=? AND COALESCE(s.resolved_at, '')=''",
            (source,),
        ).fetchall()
    return [_decode(row) for row in rows]


def resolve_events(owner_id: str, event_ids: list[str]) -> int:
    """Mark the given events resolved for one owner; returns how many changed."""
    ids = [str(event_id) for event_id in (event_ids or []) if event_id]
    if not ids:
        return 0
    init_store()
    now = _now()
    changed = 0
    with _LOCK, _connect() as conn:
        for event_id in ids:
            exists = conn.execute(
                "SELECT 1 FROM attention_events WHERE owner_id=? AND event_id=?",
                (owner_id, event_id),
            ).fetchone()
            if not exists:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO attention_item_state(owner_id,event_id,updated_at) VALUES(?,?,?)",
                (owner_id, event_id, now),
            )
            cur = conn.execute(
                "UPDATE attention_item_state SET resolved_at=?, updated_at=? "
                "WHERE owner_id=? AND event_id=? AND COALESCE(resolved_at, '')=''",
                (now, now, owner_id, event_id),
            )
            changed += cur.rowcount
    return changed


def get_event(owner_id: str, event_id: str) -> dict[str, Any] | None:
    init_store()
    with _LOCK, _connect() as conn:
        row = conn.execute("SELECT * FROM attention_events WHERE owner_id=? AND event_id=?", (owner_id, event_id)).fetchone()
    return _decode(row) if row else None


def rebuild_projection(owner_id: str) -> dict[str, Any]:
    """Record a deterministic replay checkpoint without mutating ledger or user state."""
    init_store()
    now = _now()
    with _LOCK, _connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM attention_events WHERE owner_id=?", (owner_id,)).fetchone()[0]
        conn.execute(
            "INSERT INTO attention_projection_meta(owner_id,projector_version,rebuilt_at) VALUES(?,?,?) "
            "ON CONFLICT(owner_id) DO UPDATE SET projector_version=excluded.projector_version, rebuilt_at=excluded.rebuilt_at",
            (owner_id, PROJECTOR_VERSION, now),
        )
    return {"ownerId": owner_id, "eventCount": count, "projectorVersion": PROJECTOR_VERSION, "rebuiltAt": now}
