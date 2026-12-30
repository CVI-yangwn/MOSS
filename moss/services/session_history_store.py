"""SQLite persistence for normalized agent sessions and messages."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..agent_bridge import default_registry
from ..ownership import annotate_agent_session

log = logging.getLogger(__name__)

_REPO_DIR = Path(__file__).resolve().parents[2]
_DATA_DIR = Path(os.environ.get("MOSS_SESSION_DB_DIR", _REPO_DIR / "persist" / "session_history"))
DB_PATH = Path(os.environ.get("MOSS_SESSION_DB_PATH", _DATA_DIR / "moss_sessions.sqlite3"))
DEFAULT_SNAPSHOT_DIR = Path(os.environ.get("MOSS_HOME", "~/.moss")).expanduser() / "session_history_snapshots"
SNAPSHOT_DIR = Path(os.environ.get("MOSS_SESSION_SNAPSHOT_DIR", DEFAULT_SNAPSHOT_DIR))
DEFAULT_BOS_SNAPSHOT_PREFIX = ""
BOS_SNAPSHOT_PREFIX = os.environ.get("MOSS_SESSION_BOS_PREFIX", DEFAULT_BOS_SNAPSHOT_PREFIX).rstrip("/")
REPO_BCECMD = _REPO_DIR / "bin" / "bcecmd"
PDC_ENV_DIR = Path(os.environ.get("BOS_CONFIG_DIR", _REPO_DIR / "config"))
DEFAULT_BCECMD = str(REPO_BCECMD)
BCECMD = os.environ.get("MOSS_SESSION_BCECMD") or os.environ.get("BCECMD") or DEFAULT_BCECMD
REPO_BOS_CONF_PATH = _REPO_DIR / "config" / "bos_config"
_BOS_ENABLED_DEFAULT = "1" if BOS_SNAPSHOT_PREFIX else "0"
BOS_BACKUP_ENABLED = os.environ.get("MOSS_SESSION_BOS_BACKUP_ENABLED", _BOS_ENABLED_DEFAULT).lower() not in {"0", "false", "no", "off"}
BOS_UPLOAD_TIMEOUT_SECONDS = int(os.environ.get("MOSS_SESSION_BOS_UPLOAD_TIMEOUT_SECONDS", "180"))
BOS_UPLOAD_MODE = os.environ.get("MOSS_SESSION_BOS_UPLOAD_MODE", "latest").lower()
SNAPSHOT_RETENTION_DAYS = int(os.environ.get("MOSS_SESSION_SNAPSHOT_RETENTION_DAYS", "7"))
SNAPSHOT_RETENTION_COUNT = int(os.environ.get("MOSS_SESSION_SNAPSHOT_RETENTION_COUNT", "24"))


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS schema_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  session_key TEXT PRIMARY KEY,
  node_id TEXT NOT NULL DEFAULT 'local',
  harness TEXT NOT NULL,
  session_id TEXT NOT NULL,
  local_session_id TEXT NOT NULL,
  global_session_id TEXT,
  cwd TEXT,
  title TEXT,
  status TEXT,
  alive INTEGER NOT NULL DEFAULT 0,
  tmux_session TEXT,
  owner_user_id TEXT,
  owner_username TEXT,
  last_activity TEXT,
  message_count INTEGER NOT NULL DEFAULT 0,
  capabilities_json TEXT,
  raw_json TEXT NOT NULL,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sessions_harness ON sessions(harness);
CREATE INDEX IF NOT EXISTS idx_sessions_last_activity ON sessions(last_activity);
CREATE INDEX IF NOT EXISTS idx_sessions_owner ON sessions(owner_user_id, owner_username);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_key TEXT NOT NULL REFERENCES sessions(session_key) ON DELETE CASCADE,
  message_key TEXT NOT NULL,
  ordinal INTEGER NOT NULL,
  role TEXT,
  timestamp TEXT,
  content_text TEXT,
  raw_json TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  first_seen_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(session_key, message_key)
);

CREATE INDEX IF NOT EXISTS idx_messages_session_ordinal ON messages(session_key, ordinal);
CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages(timestamp);
CREATE INDEX IF NOT EXISTS idx_messages_role ON messages(role);
CREATE INDEX IF NOT EXISTS idx_messages_content_hash ON messages(content_hash);

CREATE TABLE IF NOT EXISTS sync_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,
  session_count INTEGER NOT NULL DEFAULT 0,
  message_count INTEGER NOT NULL DEFAULT 0,
  error TEXT
);

CREATE TABLE IF NOT EXISTS snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  db_path TEXT NOT NULL,
  snapshot_path TEXT NOT NULL,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  session_count INTEGER NOT NULL DEFAULT 0,
  message_count INTEGER NOT NULL DEFAULT 0
);

INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', '1');
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _sqlite_is_corrupt(exc: Exception) -> bool:
    text = str(exc).lower()
    return (
        "database disk image is malformed" in text
        or "file is not a database" in text
        or "database is corrupted" in text
    )


def _integrity_ok(path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        with sqlite3.connect(str(path), timeout=10) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
            return bool(row and row[0] == "ok")
    except Exception:
        return False


def _db_counts_quick(path: Path) -> tuple[int, int] | None:
    try:
        with sqlite3.connect(str(path), timeout=10) as conn:
            sessions = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
            messages = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            return sessions, messages
    except Exception:
        return None


def _best_valid_snapshot() -> Path | None:
    for candidate in _snapshot_candidates():
        if _integrity_ok(candidate):
            return candidate
    return None


def _snapshot_candidates() -> list[Path]:
    candidates: list[Path] = []
    latest = SNAPSHOT_DIR / "moss_sessions.latest.sqlite3"
    if latest.is_file():
        candidates.append(latest)
    if SNAPSHOT_DIR.is_dir():
        snapshots = sorted(
            (p for p in SNAPSHOT_DIR.glob("moss_sessions.*.sqlite3") if p.name != "moss_sessions.latest.sqlite3"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        candidates.extend(snapshots)
    seen: set[str] = set()
    unique = []
    for path in candidates:
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def _move_corrupt_db(path: Path, reason: str) -> list[str]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    moved = []
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(path) + suffix)
        if not src.exists():
            continue
        dst = src.with_name(f"{src.name}.corrupt.{stamp}")
        os.replace(src, dst)
        moved.append(str(dst))
    log.warning("moved corrupt session history DB aside: %s reason=%s", moved, reason)
    return moved


def _recover_db_if_needed(path: Path = DB_PATH) -> dict:
    if path != DB_PATH:
        return {"recovered": False, "reason": "non-primary-db"}
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        candidate = _best_valid_snapshot()
        if candidate:
            shutil.copy2(candidate, path)
            log.warning("restored missing session history DB from snapshot: %s -> %s", candidate, path)
            return {"recovered": True, "source": str(candidate), "reason": "missing"}
        return {"recovered": False, "reason": "missing"}

    # Hot path: a small indexed read is enough to prove the DB is openable for
    # status/sync. Full integrity_check on a 170MB SQLite file over GPFS can
    # take 10s+, so reserve it for recovery candidates.
    counts = _db_counts_quick(path)
    if counts is not None:
        candidate = _best_valid_snapshot() if counts == (0, 0) else None
        if counts == (0, 0) and candidate and candidate.stat().st_size > max(path.stat().st_size * 10, 1024 * 1024):
            backup = _move_corrupt_db(path, "empty_primary_with_valid_snapshot")
            shutil.copy2(candidate, path)
            log.warning("restored empty session history DB from snapshot: %s -> %s", candidate, path)
            return {
                "recovered": True,
                "source": str(candidate),
                "reason": "empty_primary_with_valid_snapshot",
                "movedCorruptFiles": backup,
            }
        return {"recovered": False, "reason": "ok"}

    if _integrity_ok(path):
        return {"recovered": False, "reason": "ok"}

    moved = _move_corrupt_db(path, "integrity_check_failed")
    candidate = _best_valid_snapshot()
    if candidate:
        shutil.copy2(candidate, path)
        log.warning("restored session history DB from snapshot: %s -> %s", candidate, path)
        return {
            "recovered": True,
            "source": str(candidate),
            "movedCorruptFiles": moved,
        }
    return {
        "recovered": False,
        "movedCorruptFiles": moved,
        "error": "No valid session history snapshot found; DB will be reinitialized",
    }


def init_db(path: Path | None = None) -> Path:
    path = path or DB_PATH
    _recover_db_if_needed(path)
    with _connect(path) as conn:
        try:
            conn.executescript(SCHEMA)
        except sqlite3.DatabaseError as exc:
            if path == DB_PATH and _sqlite_is_corrupt(exc):
                _recover_db_if_needed(path)
                with _connect(path) as recovered:
                    recovered.executescript(SCHEMA)
            else:
                raise
    return path


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _session_key(session: dict) -> str:
    return (
        session.get("globalSessionId")
        or f"{session.get('fleetNodeId') or session.get('nodeId') or 'local'}:"
        f"{(session.get('harness') or session.get('kind') or 'claude').lower()}:"
        f"{session.get('localSessionId') or session.get('sessionId') or ''}"
    )


def _safe_name(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in value)
    return cleaned.strip("-") or "unknown"


def _bos_enabled() -> bool:
    return BOS_BACKUP_ENABLED and bool(BOS_SNAPSHOT_PREFIX)


def _message_text(message: dict) -> str:
    chunks: list[str] = []
    content = message.get("content")
    if isinstance(content, str):
        chunks.append(content)
    elif isinstance(content, (dict, list)):
        chunks.append(_json_dumps(content))
    for part in message.get("parts") or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and part.get("text"):
            chunks.append(str(part["text"]))
        elif part.get("type") in {"tool_use", "tool_result", "thinking"}:
            chunks.append(_json_dumps(part))
    return "\n".join(chunk.strip() for chunk in chunks if str(chunk).strip())


def _message_key(message: dict, ordinal: int) -> tuple[str, str, str]:
    text = _message_text(message)
    raw = _json_dumps(message)
    content_hash = sha256((text or raw).encode("utf-8", errors="replace")).hexdigest()
    explicit = message.get("uuid") or message.get("id")
    if explicit:
        return str(explicit), text, content_hash
    seed = f"{message.get('role','')}|{message.get('timestamp','')}|{ordinal}|{content_hash}"
    return "generated:" + sha256(seed.encode()).hexdigest(), text, content_hash


def _upsert_session(conn: sqlite3.Connection, session: dict, seen_at: str) -> str:
    key = _session_key(session)
    harness = (session.get("harness") or session.get("kind") or "claude").lower()
    raw_json = _json_dumps(session)
    conn.execute(
        """
        INSERT INTO sessions (
          session_key, node_id, harness, session_id, local_session_id, global_session_id,
          cwd, title, status, alive, tmux_session, owner_user_id, owner_username,
          last_activity, message_count, capabilities_json, raw_json,
          first_seen_at, last_seen_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(session_key) DO UPDATE SET
          node_id=excluded.node_id,
          harness=excluded.harness,
          session_id=excluded.session_id,
          local_session_id=excluded.local_session_id,
          global_session_id=excluded.global_session_id,
          cwd=excluded.cwd,
          title=excluded.title,
          status=excluded.status,
          alive=excluded.alive,
          tmux_session=excluded.tmux_session,
          owner_user_id=excluded.owner_user_id,
          owner_username=excluded.owner_username,
          last_activity=excluded.last_activity,
          message_count=excluded.message_count,
          capabilities_json=excluded.capabilities_json,
          raw_json=excluded.raw_json,
          last_seen_at=excluded.last_seen_at,
          updated_at=excluded.updated_at
        """,
        (
            key,
            session.get("fleetNodeId") or session.get("nodeId") or "local",
            harness,
            session.get("sessionId") or "",
            session.get("localSessionId") or session.get("sessionId") or "",
            session.get("globalSessionId"),
            session.get("cwd"),
            session.get("title") or session.get("cwdShort"),
            session.get("status"),
            1 if session.get("alive") else 0,
            session.get("tmuxSession") or session.get("inTmux") or session.get("tmuxName"),
            session.get("ownerUserId"),
            session.get("ownerUsername"),
            str(session.get("lastActivity") or ""),
            int(session.get("messageCount") or 0),
            _json_dumps(session.get("capabilities") or {}),
            raw_json,
            seen_at,
            seen_at,
            seen_at,
        ),
    )
    return key


def _upsert_messages(conn: sqlite3.Connection, session_key: str, messages: list[dict], seen_at: str) -> int:
    changed = 0
    for ordinal, message in enumerate(messages):
        message_key, text, content_hash = _message_key(message, ordinal)
        cursor = conn.execute(
            """
            INSERT INTO messages (
              session_key, message_key, ordinal, role, timestamp, content_text,
              raw_json, content_hash, first_seen_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_key, message_key) DO UPDATE SET
              ordinal=excluded.ordinal,
              role=excluded.role,
              timestamp=excluded.timestamp,
              content_text=excluded.content_text,
              raw_json=excluded.raw_json,
              content_hash=excluded.content_hash,
              updated_at=excluded.updated_at
            """,
            (
                session_key,
                message_key,
                ordinal,
                message.get("role"),
                message.get("timestamp"),
                text,
                _json_dumps(message),
                content_hash,
                seen_at,
                seen_at,
            ),
        )
        changed += cursor.rowcount
    return changed


def sync_agent_history() -> dict:
    """Discover local harness sessions and persist normalized metadata/history.

    Metadata is updated for every discovered session on every run. Message
    history is backfilled in bounded batches so a large first sync cannot pin
    the web process. Set MOSS_SESSION_DB_HISTORY_LIMIT=0 for full per-session
    history reads, and MOSS_SESSION_DB_MAX_HISTORY_SESSIONS to control batch size.
    """
    init_db()
    started = _now()
    run_id: int | None = None
    session_count = 0
    message_count = 0
    history_synced = 0
    history_limit = int(os.environ.get("MOSS_SESSION_DB_HISTORY_LIMIT", "1000"))
    max_history_sessions = max(1, int(os.environ.get("MOSS_SESSION_DB_MAX_HISTORY_SESSIONS", "4")))
    try:
        sessions = sorted(
            default_registry.discover_sessions(),
            key=lambda s: (bool(s.get("alive")), str(s.get("lastActivity") or "")),
            reverse=True,
        )
        with _connect() as conn:
            run = conn.execute(
                "INSERT INTO sync_runs(started_at, status) VALUES (?, ?)",
                (started, "running"),
            )
            run_id = int(run.lastrowid)
            existing = {
                row["session_key"]: {
                    "message_count": int(row["message_count"] or 0),
                    "stored_messages": int(row["stored_messages"] or 0),
                    "last_activity": row["last_activity"] or "",
                }
                for row in conn.execute(
                    """
                    SELECT s.session_key, s.message_count, s.last_activity, COUNT(m.id) AS stored_messages
                    FROM sessions s
                    LEFT JOIN messages m ON m.session_key = s.session_key
                    GROUP BY s.session_key
                    """
                )
            }

            history_queue: list[tuple[dict, str]] = []
            for session in sessions:
                session = annotate_agent_session(dict(session))
                key = _upsert_session(conn, session, started)
                prev = existing.get(key, {})
                raw_count = int(session.get("messageCount") or 0)
                should_sync_history = (
                    bool(session.get("alive"))
                    or int(prev.get("stored_messages") or 0) == 0
                    or int(prev.get("message_count") or 0) != raw_count
                    or str(prev.get("last_activity") or "") != str(session.get("lastActivity") or "")
                )
                if should_sync_history:
                    history_queue.append((session, key))
                session_count += 1
            conn.commit()

            for session, key in history_queue[:max_history_sessions]:
                history = default_registry.history(
                    session.get("sessionId") or "",
                    session.get("harness") or session.get("kind"),
                    history_limit,
                    0,
                )
                messages = (history or {}).get("messages") or []
                _upsert_messages(conn, key, messages, started)
                message_count += len(messages)
                history_synced += 1
                conn.commit()
            conn.execute(
                """
                UPDATE sync_runs
                SET finished_at=?, status=?, session_count=?, message_count=?
                WHERE id=?
                """,
                (_now(), "ok", session_count, message_count, run_id),
            )
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {
            "success": True,
            "sessionCount": session_count,
            "messageCount": message_count,
            "historySessionsSynced": history_synced,
            "historySessionsQueued": len(history_queue),
            "historyLimit": history_limit,
        }
    except Exception as exc:
        log.warning("session history sync failed: %s", exc)
        if run_id is not None:
            with _connect() as conn:
                conn.execute(
                    "UPDATE sync_runs SET finished_at=?, status=?, error=? WHERE id=?",
                    (_now(), "error", str(exc), run_id),
                )
        return {"success": False, "error": str(exc), "sessionCount": session_count, "messageCount": message_count}


def _counts(conn: sqlite3.Connection) -> tuple[int, int]:
    sessions = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
    messages = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
    return sessions, messages


def _content_version(conn: sqlite3.Connection, owner_id: str | None = None) -> str:
    if owner_id:
        row = conn.execute(
            """
            SELECT MAX(v) FROM (
              SELECT MAX(s.updated_at) AS v FROM sessions s WHERE s.owner_user_id = ?
              UNION ALL
              SELECT MAX(m.updated_at) AS v
              FROM messages m
              JOIN sessions s ON s.session_key = m.session_key
              WHERE s.owner_user_id = ?
            )
            """,
            (owner_id, owner_id),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT MAX(v) FROM (
              SELECT MAX(updated_at) AS v FROM sessions
              UNION ALL
              SELECT MAX(updated_at) AS v FROM messages
            )
            """
        ).fetchone()
    return str(row[0] or "")


def _bos_uri_for(local_path: Path, snapshot_dir: Path) -> str:
    rel = local_path.resolve().relative_to(snapshot_dir.resolve())
    return f"{BOS_SNAPSHOT_PREFIX}/{rel.as_posix()}"


def _bcecmd_path() -> str | None:
    moss_home = Path(os.environ.get("MOSS_HOME", "~/.moss")).expanduser()
    candidates = [
        Path(BCECMD),
        REPO_BCECMD,
        moss_home / "bin" / "bcecmd",
        PDC_ENV_DIR / "bcecmd",
        PDC_ENV_DIR / "bcecmd_tools" / "bcecmd",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which(BCECMD) or shutil.which("bcecmd")


def _bos_conf_path() -> str:
    value = os.environ.get("MOSS_SESSION_BOS_CONF_PATH")
    candidates = []
    if value:
        candidates.append(Path(value).expanduser())
    candidates.extend([
        REPO_BOS_CONF_PATH,
        PDC_ENV_DIR / "bos_config",
    ])
    for candidate in candidates:
        if candidate.is_dir():
            return str(candidate)
    return ""


def _run_bos_cp(local_path: Path, bos_uri: str) -> dict:
    bcecmd = _bcecmd_path()
    if not bcecmd:
        return {"success": False, "localPath": str(local_path), "bosUri": bos_uri, "error": f"bcecmd not found; checked {BCECMD}, {REPO_BCECMD}, {PDC_ENV_DIR / 'bcecmd'}"}
    cmd = [bcecmd]
    conf_path = _bos_conf_path()
    if conf_path:
        cmd.extend(["--conf-path", conf_path])
    cmd.extend(["bos", "cp", str(local_path), bos_uri])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=BOS_UPLOAD_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        output = _process_output_summary(getattr(exc, "stdout", "") or "", getattr(exc, "stderr", "") or "")
        error = f"timeout after {BOS_UPLOAD_TIMEOUT_SECONDS}s"
        if output:
            error = f"{error}: {output}"
        return {"success": False, "localPath": str(local_path), "bosUri": bos_uri, "error": error}
    except Exception as exc:
        return {"success": False, "localPath": str(local_path), "bosUri": bos_uri, "error": str(exc)}
    if proc.returncode != 0:
        error = _process_output_summary(proc.stdout, proc.stderr)
        return {"success": False, "localPath": str(local_path), "bosUri": bos_uri, "error": error or f"exit {proc.returncode}"}
    return {"success": True, "localPath": str(local_path), "bosUri": bos_uri}


def _process_output_summary(stdout: str | bytes | None, stderr: str | bytes | None) -> str:
    def _decode(value: str | bytes | None) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode(errors="replace")
        return value

    text = "\n".join(part for part in (_decode(stderr), _decode(stdout)) if part)
    text = text.replace("\r", "\n")
    lines = []
    for line in text.splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        if cleaned.startswith("progress bar for copy upload:"):
            continue
        cleaned = re.sub(r"\[[\-_> ]+\]\s*\d+(?:\.\d+)?%.*", "", cleaned).strip()
        if cleaned:
            lines.append(cleaned)
    if not lines:
        return ""
    return " | ".join(lines[-4:])[:800]


def _bos_manifest_path(snapshot_dir: Path) -> Path:
    return snapshot_dir / "moss_sessions.bos_manifest.json"


def _load_bos_manifest(snapshot_dir: Path) -> dict:
    path = _bos_manifest_path(snapshot_dir)
    if not path.is_file():
        return {"objects": {}}
    try:
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"objects": {}}
    except Exception:
        return {"objects": {}}


def _save_bos_manifest(snapshot_dir: Path, manifest: dict) -> None:
    path = _bos_manifest_path(snapshot_dir)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _bos_object_signature(path: Path, meta: dict, owner: dict | None = None) -> dict:
    source = owner or meta
    return {
        "sessionCount": int(source.get("sessionCount") or 0),
        "messageCount": int(source.get("messageCount") or 0),
        "contentVersion": str(source.get("contentVersion") or ""),
    }


def _bos_data_targets(meta: dict) -> list[tuple[Path, dict | None]]:
    mode = BOS_UPLOAD_MODE if BOS_UPLOAD_MODE in {"latest", "all"} else "latest"
    targets: list[tuple[Path, dict | None]] = []
    keys = ("snapshotPath", "latestPath") if mode == "all" else ("latestPath",)
    for key in keys:
        value = meta.get(key)
        if value:
            targets.append((Path(value), None))
    for owner in meta.get("ownerSnapshots") or []:
        for key in keys:
            value = owner.get(key)
            if value:
                targets.append((Path(value), owner))
    return targets


def _bos_metadata_targets(meta: dict) -> list[Path]:
    targets = []
    value = meta.get("metadataPath")
    if value:
        targets.append(Path(value))
    for owner in meta.get("ownerSnapshots") or []:
        value = owner.get("metadataPath")
        if value:
            targets.append(Path(value))
    return targets


def _timestamped_snapshot_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    pattern = re.compile(r"^moss_sessions\.\d{8}T\d{6}Z\.sqlite3$")
    return sorted(
        (p for p in directory.glob("moss_sessions.*.sqlite3") if pattern.match(p.name)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def prune_snapshot_files(snapshot_dir: Path | None = None) -> dict:
    """Prune timestamped GPFS snapshots; keep latest files and metadata."""
    snapshot_dir = snapshot_dir or SNAPSHOT_DIR
    retention_days = max(0, SNAPSHOT_RETENTION_DAYS)
    retention_count = max(0, SNAPSHOT_RETENTION_COUNT)
    if retention_days == 0 and retention_count == 0:
        return {"enabled": False, "deleted": [], "kept": 0}

    cutoff = time.time() - retention_days * 86400 if retention_days else None
    deleted = []
    errors = []
    kept = 0

    dirs = [snapshot_dir]
    users_dir = snapshot_dir / "users"
    if users_dir.is_dir():
        dirs.extend(p for p in users_dir.iterdir() if p.is_dir())

    for directory in dirs:
        files = _timestamped_snapshot_files(directory)
        for index, path in enumerate(files):
            keep_by_count = retention_count and index < retention_count
            keep_by_age = cutoff is not None and path.stat().st_mtime >= cutoff
            if keep_by_count or keep_by_age:
                kept += 1
                continue
            try:
                path.unlink()
                deleted.append(str(path))
            except Exception as exc:
                errors.append({"path": str(path), "error": str(exc)})

    return {
        "enabled": True,
        "retentionDays": retention_days,
        "retentionCount": retention_count,
        "deleted": deleted,
        "deletedCount": len(deleted),
        "kept": kept,
        "errors": errors,
    }


def _upload_bos_snapshots(meta: dict, snapshot_dir: Path) -> dict:
    if not _bos_enabled():
        return {"success": False, "enabled": False, "uploaded": [], "skipped": [], "errors": []}

    seen: set[str] = set()
    manifest = _load_bos_manifest(snapshot_dir)
    objects = manifest.setdefault("objects", {})
    uploaded = []
    skipped = []
    errors = []
    for path, owner in _bos_data_targets(meta):
        path_key = str(path)
        if path_key in seen:
            continue
        seen.add(path_key)
        if not path.is_file():
            errors.append({"localPath": path_key, "error": "file not found"})
            continue
        bos_uri = _bos_uri_for(path, snapshot_dir)
        signature = _bos_object_signature(path, meta, owner)
        if objects.get(bos_uri, {}).get("signature") == signature:
            skipped.append({"localPath": path_key, "bosUri": bos_uri, "reason": "unchanged"})
            continue
        result = _run_bos_cp(path, bos_uri)
        if result.get("success"):
            objects[bos_uri] = {
                "signature": signature,
                "uploadedAt": _now(),
                "localPath": path_key,
            }
            uploaded.append(result)
        else:
            errors.append(result)
    if uploaded:
        _save_bos_manifest(snapshot_dir, manifest)
    return {
        "success": not errors,
        "enabled": True,
        "prefix": BOS_SNAPSHOT_PREFIX,
        "mode": BOS_UPLOAD_MODE if BOS_UPLOAD_MODE in {"latest", "all"} else "latest",
        "uploaded": uploaded,
        "skipped": skipped,
        "errors": errors,
    }


def snapshot_database(snapshot_dir: Path | None = None) -> dict:
    """Create a consistent SQLite snapshot under GPFS."""
    snapshot_dir = snapshot_dir or SNAPSHOT_DIR
    init_db()
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    tmp_path = snapshot_dir / f"moss_sessions.{stamp}.sqlite3.tmp"
    snapshot_path = snapshot_dir / f"moss_sessions.{stamp}.sqlite3"
    latest_path = snapshot_dir / "moss_sessions.latest.sqlite3"
    latest_meta = snapshot_dir / "moss_sessions.latest.json"

    with _connect(DB_PATH) as src, sqlite3.connect(str(tmp_path), timeout=30) as dst:
        src.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        src.backup(dst)
        session_count, message_count = _counts(src)
        content_version = _content_version(src)
        owner_snapshots = _snapshot_owner_databases(src, snapshot_dir, stamp)

    os.replace(tmp_path, snapshot_path)
    shutil.copy2(snapshot_path, latest_path)
    size = snapshot_path.stat().st_size
    meta = {
        "createdAt": _now(),
        "dbPath": str(DB_PATH),
        "snapshotPath": str(snapshot_path),
        "latestPath": str(latest_path),
        "metadataPath": str(latest_meta),
        "sizeBytes": size,
        "sessionCount": session_count,
        "messageCount": message_count,
        "contentVersion": content_version,
        "ownerSnapshots": owner_snapshots,
    }
    with open(latest_meta, "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    bos_result = _upload_bos_snapshots(meta, snapshot_dir)
    meta["bosBackup"] = bos_result
    cleanup = prune_snapshot_files(snapshot_dir)
    meta["retention"] = cleanup
    with open(latest_meta, "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    if bos_result.get("enabled") and bos_result.get("uploaded"):
        meta_targets = _bos_metadata_targets(meta)
        manifest_path = _bos_manifest_path(snapshot_dir)
        if manifest_path.is_file():
            meta_targets.append(manifest_path)
        for meta_path in meta_targets:
            meta_upload = _run_bos_cp(meta_path, _bos_uri_for(meta_path, snapshot_dir))
            if meta_upload.get("success"):
                meta["bosBackup"]["uploaded"].append(meta_upload)
            else:
                meta["bosBackup"]["success"] = False
                meta["bosBackup"]["errors"].append(meta_upload)
        with open(latest_meta, "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO snapshots(created_at, db_path, snapshot_path, size_bytes, session_count, message_count)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (meta["createdAt"], str(DB_PATH), str(snapshot_path), size, session_count, message_count),
        )
    return {"success": True, **meta}


def _owner_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute(
        """
        SELECT owner_user_id, COALESCE(MAX(owner_username), owner_user_id) AS owner_username
        FROM sessions
        WHERE owner_user_id IS NOT NULL AND owner_user_id != '' AND owner_user_id != 'user:shared'
        GROUP BY owner_user_id
        ORDER BY owner_user_id
        """
    ))


def _snapshot_owner_databases(src: sqlite3.Connection, snapshot_dir: Path, stamp: str) -> list[dict]:
    snapshots = []
    users_dir = snapshot_dir / "users"
    users_dir.mkdir(parents=True, exist_ok=True)
    for row in _owner_rows(src):
        owner_id = row["owner_user_id"]
        owner_username = row["owner_username"] or owner_id
        owner_dir = users_dir / _safe_name(owner_id)
        owner_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = owner_dir / f"moss_sessions.{stamp}.sqlite3.tmp"
        snapshot_path = owner_dir / f"moss_sessions.{stamp}.sqlite3"
        latest_path = owner_dir / "moss_sessions.latest.sqlite3"
        latest_meta = owner_dir / "moss_sessions.latest.json"
        with sqlite3.connect(str(tmp_path), timeout=30) as dst:
            dst.execute("PRAGMA foreign_keys=ON")
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.execute("DELETE FROM sessions WHERE owner_user_id IS NULL OR owner_user_id != ?", (owner_id,))
            dst.execute("DELETE FROM sync_runs")
            dst.execute("DELETE FROM snapshots")
            dst.commit()
            dst.execute("VACUUM")
            dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            session_count, message_count = _counts(dst)
            content_version = _content_version(dst)
        os.replace(tmp_path, snapshot_path)
        shutil.copy2(snapshot_path, latest_path)
        meta = {
            "createdAt": _now(),
            "ownerUserId": owner_id,
            "ownerUsername": owner_username,
            "snapshotPath": str(snapshot_path),
            "latestPath": str(latest_path),
            "metadataPath": str(latest_meta),
            "sizeBytes": snapshot_path.stat().st_size,
            "sessionCount": session_count,
            "messageCount": message_count,
            "contentVersion": content_version,
        }
        with open(latest_meta, "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        snapshots.append(meta)
    return snapshots


def get_store_status() -> dict:
    recovery = _recover_db_if_needed(DB_PATH)
    init_db()
    with _connect() as conn:
        session_count, message_count = _counts(conn)
        last_sync = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        last_snapshot = conn.execute("SELECT * FROM snapshots ORDER BY id DESC LIMIT 1").fetchone()
        owners = [
            dict(row)
            for row in conn.execute(
                """
                SELECT
                  COALESCE(owner_user_id, 'unknown') AS ownerUserId,
                  COALESCE(MAX(owner_username), MAX(owner_user_id), 'unknown') AS ownerUsername,
                  COUNT(DISTINCT s.session_key) AS sessionCount,
                  COUNT(m.id) AS messageCount,
                  MAX(COALESCE(s.last_activity, s.updated_at)) AS lastActivity
                FROM sessions s
                LEFT JOIN messages m ON m.session_key = s.session_key
                GROUP BY COALESCE(owner_user_id, 'unknown')
                ORDER BY sessionCount DESC, ownerUserId
                """
            )
        ]
    latest_meta_path = SNAPSHOT_DIR / "moss_sessions.latest.json"
    latest_meta = None
    if latest_meta_path.is_file():
        try:
            with open(latest_meta_path) as f:
                latest_meta = json.load(f)
        except Exception as exc:
            latest_meta = {"error": str(exc), "metadataPath": str(latest_meta_path)}
    return {
        "dbPath": str(DB_PATH),
        "snapshotDir": str(SNAPSHOT_DIR),
        "bosBackupEnabled": _bos_enabled(),
        "bosSnapshotPrefix": BOS_SNAPSHOT_PREFIX,
        "sessionCount": session_count,
        "messageCount": message_count,
        "owners": owners,
        "lastSync": dict(last_sync) if last_sync else None,
        "lastSnapshot": dict(last_snapshot) if last_snapshot else None,
        "latestSnapshotMetadata": latest_meta,
        "recovery": recovery if recovery.get("recovered") or recovery.get("error") else None,
    }


def sync_and_snapshot() -> dict:
    started = time.monotonic()
    sync_result = sync_agent_history()
    snapshot_result = snapshot_database() if sync_result.get("success") else {"success": False}
    return {
        "success": bool(sync_result.get("success") and snapshot_result.get("success")),
        "sync": sync_result,
        "snapshot": snapshot_result,
        "elapsedSeconds": round(time.monotonic() - started, 3),
    }
