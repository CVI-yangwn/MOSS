#!/usr/bin/env python3
"""Inspect/export MOSS history snapshots."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def default_snapshot_dir() -> Path:
    configured = os.environ.get("MOSS_SESSION_SNAPSHOT_DIR") or os.environ.get("MOSS_HISTORY_SNAPSHOT_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path(os.environ.get("MOSS_HOME", "~/.moss")).expanduser() / "session_history_snapshots"


def safe_name(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in value).strip("-") or "unknown"


def owner_id(owner: str) -> str:
    owner = owner.strip()
    if owner.startswith(("user:", "sk:")):
        return owner
    return "user:" + owner.lower()


def find_snapshot(owner: str = "", snapshot: str = "", snapshot_dir: Path | None = None) -> tuple[Path, str]:
    snapshot_dir = snapshot_dir or default_snapshot_dir()
    if snapshot:
        path = Path(snapshot).expanduser()
        if not path.is_file():
            raise SystemExit(f"snapshot not found: {path}")
        return path, owner_id(owner) if owner else ""
    if owner:
        oid = owner_id(owner)
        path = snapshot_dir / "users" / safe_name(oid) / "moss_sessions.latest.sqlite3"
        if not path.is_file():
            raise SystemExit(f"owner snapshot not found: {path}")
        return path, oid
    path = snapshot_dir / "moss_sessions.latest.sqlite3"
    if not path.is_file():
        raise SystemExit(f"global snapshot not found: {path}")
    return path, ""


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def list_sessions(conn: sqlite3.Connection, owner: str = "", limit: int = 50) -> None:
    where = ""
    params: list[object] = []
    if owner:
        where = "WHERE owner_user_id = ?"
        params.append(owner)
    rows = conn.execute(
        f"""
        SELECT s.session_key, s.session_id, s.harness, s.cwd, s.title, s.owner_username,
               s.last_activity, COUNT(m.id) AS stored_messages
        FROM sessions s
        LEFT JOIN messages m ON m.session_key = s.session_key
        {where}
        GROUP BY s.session_key
        ORDER BY COALESCE(s.last_activity, s.updated_at) DESC
        LIMIT ?
        """,
        [*params, limit],
    ).fetchall()
    for row in rows:
        print(
            f"{row['session_id'][:8]:8s}  {row['harness']:7s}  "
            f"{row['stored_messages']:5d} msgs  {row['last_activity'] or '-':24s}  "
            f"{row['title'] or ''}  {row['cwd'] or ''}"
        )


def parse_turn_range(value: str) -> tuple[int | None, int | None]:
    if not value:
        return None, None
    parts = value.replace("~", "-").replace(",", "-").split("-", 1)
    start = int(parts[0])
    end = int(parts[1]) if len(parts) > 1 and parts[1] else start
    if start < 1 or end < start:
        raise SystemExit("invalid --turn-range")
    return start, end


def message_text(message: dict, compact: bool = False) -> str:
    chunks = []
    content = message.get("content")
    if isinstance(content, str):
        chunks.append(content)
    elif isinstance(content, (dict, list)):
        chunks.append(json.dumps(content, ensure_ascii=False, indent=None if compact else 2))
    for part in message.get("parts") or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and part.get("text"):
            chunks.append(str(part["text"]))
        elif not compact and part.get("type") in {"tool_use", "tool_result", "thinking"}:
            chunks.append(json.dumps(part, ensure_ascii=False, indent=2))
    return "\n".join(str(x).strip() for x in chunks if str(x).strip())


def filter_turns(messages: list[dict], start: int | None, end: int | None) -> list[dict]:
    if start is None and end is None:
        return messages
    start = start or 1
    end = end or start
    current = 0
    out = []
    for msg in messages:
        if msg.get("role") == "user":
            current += 1
        if current and start <= current <= end:
            out.append(msg)
    return out


def export_session(
    conn: sqlite3.Connection,
    session_ref: str,
    owner: str = "",
    compact: bool = False,
    turn_range: str = "",
) -> str:
    params: list[object] = [session_ref, session_ref, session_ref]
    owner_clause = ""
    if owner:
        owner_clause = "AND owner_user_id = ?"
        params.append(owner)
    session = conn.execute(
        f"""
        SELECT * FROM sessions
        WHERE (session_key = ? OR session_id = ? OR local_session_id = ?)
        {owner_clause}
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if not session:
        raise SystemExit("session not found in snapshot")
    rows = conn.execute(
        "SELECT * FROM messages WHERE session_key = ? ORDER BY ordinal, id",
        (session["session_key"],),
    ).fetchall()
    messages = [json.loads(row["raw_json"]) for row in rows]
    start, end = parse_turn_range(turn_range)
    messages = filter_turns(messages, start, end)
    if compact:
        messages = [m for m in messages if m.get("role") in {"user", "assistant", "system", "system_error"}]

    lines = [
        f"# MOSS History Handoff: {session['title'] or session['session_id']}",
        "",
        f"- Session: `{session['session_id']}`",
        f"- Harness: `{session['harness']}`",
        f"- Owner: `{session['owner_username'] or session['owner_user_id'] or ''}`",
        f"- CWD: `{session['cwd'] or ''}`",
        f"- Exported: `{datetime.now(timezone.utc).isoformat()}`",
        f"- Mode: `{'compact' if compact else 'full'}`",
    ]
    if start or end:
        lines.append(f"- Turns: `{start}-{end}`")
    lines.extend(["", "## Conversation", ""])
    role_names = {"user": "User", "assistant": "Assistant", "tool_result": "Tool Result", "system_error": "System Error"}
    for msg in messages:
        if compact and msg.get("role") not in {"user", "assistant", "system", "system_error"}:
            continue
        text = message_text(msg, compact=compact).strip()
        if not text:
            continue
        lines.append(f"### {role_names.get(msg.get('role'), str(msg.get('role')).title())}")
        lines.append("")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner", default=os.environ.get("MOSS_RESTORE_OWNER", ""))
    parser.add_argument("--snapshot", default="")
    parser.add_argument("--snapshot-dir", default=str(default_snapshot_dir()))
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--session", default="")
    parser.add_argument("--compact", action="store_true")
    parser.add_argument("--turn-range", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    snapshot, oid = find_snapshot(args.owner, args.snapshot, Path(args.snapshot_dir))
    with connect(snapshot) as conn:
        if args.list:
            list_sessions(conn, oid, args.limit)
            return
        if not args.session:
            raise SystemExit("--session is required unless --list is used")
        content = export_session(conn, args.session, oid, args.compact, args.turn_range)
    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content)
        print(str(out))
    else:
        print(content)


if __name__ == "__main__":
    main()
