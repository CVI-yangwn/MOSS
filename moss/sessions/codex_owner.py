"""Importing Codex rollouts into owner-scoped CODEX_HOMEs."""

import glob
import json
import os
import shutil
import sqlite3
import subprocess
import time
import uuid as uuid_mod
from datetime import datetime

from ..agent_secrets import owner_harness_home
from .ids import _validate_session_id
from .codex_common import _codex_home_for_session_path
from .codex_history import _codex_private_fork_snapshot


def prepare_codex_owner_history(session_id: str, meta: dict, owner_user_id: str, *, for_fork: bool = False) -> dict:
    """Import a discovered Codex rollout into an owner-scoped CODEX_HOME.

    Codex validates fork/resume rollout paths after resolving them. A symlink
    that points back to ``~/.codex`` therefore still fails the "inside
    CODEX_HOME" check. Keep the compatibility API name but materialize the file
    as an independent in-home snapshot instead.
    """
    if not _validate_session_id(session_id):
        return {"success": True, "linked": False}

    source_path = str(meta.get("jsonlPath") or "")
    if not source_path:
        return {"success": False, "error": "Codex session history path is unavailable"}
    jsonl_path = os.path.abspath(source_path)
    if not os.path.isfile(jsonl_path):
        return {"success": False, "error": "Codex session history file is missing"}

    owner_home = os.path.abspath(owner_harness_home(owner_user_id, "codex"))
    # Fork sources are private, write-once imports. Never refresh a shared
    # UUID target or repoint the live parent's thread row: the CLI consumes
    # this exact path asynchronously, after create_tmux_session has returned.
    if for_fork:
        snapshot_id = str(uuid_mod.uuid4())
        target = os.path.join(owner_home, "sessions", "moss-fork-sources",
                              snapshot_id, f"rollout-{datetime.now().strftime('%Y-%m-%dT%H-%M-%S')}-{snapshot_id}.jsonl")
        result = _materialize_codex_owner_rollout(jsonl_path, target, session_id)
        if not result.get("success"):
            return result
        # Native Codex fork accepts a UUID, not a rollout path. Give each
        # immutable import its own identity and index row, leaving parent intact.
        records = []
        source_meta = None
        with open(target, encoding="utf-8") as stream:
            for line in stream:
                record = json.loads(line)
                if record.get("type") == "session_meta" and source_meta is None:
                    source_meta = record
                else:
                    records.append(record)
        if source_meta is None:
            return {"success": False, "error": "Codex fork source has no session metadata"}
        source_meta.setdefault("payload", {})["id"] = snapshot_id
        ancestor_records = []
        ancestor_id = source_meta["payload"].get("forked_from_id")
        visited = set()
        ancestor_path = jsonl_path
        while _validate_session_id(ancestor_id) and ancestor_id not in visited:
            visited.add(ancestor_id)
            ancestor = _codex_private_fork_snapshot(ancestor_path, ancestor_id)
            if ancestor is None:
                break
            with open(ancestor, encoding="utf-8") as stream:
                older_meta = None
                older_records = []
                for line in stream:
                    record = json.loads(line)
                    if record.get("type") == "session_meta" and older_meta is None:
                        older_meta = record
                    else:
                        older_records.append(record)
            ancestor_records = older_records + ancestor_records
            ancestor_id = (older_meta or {}).get("payload", {}).get("forked_from_id")
            ancestor_path = str(ancestor)
        if ancestor_records:
            source_meta["payload"].pop("forked_from_id", None)
        rewritten = f"{target}.tmp-{os.getpid()}-{uuid_mod.uuid4().hex}"
        try:
            with open(rewritten, "w", encoding="utf-8") as stream:
                for record in [source_meta, *ancestor_records, *records]:
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            os.chmod(rewritten, 0o600)
            os.replace(rewritten, target)
        finally:
            if os.path.exists(rewritten):
                os.unlink(rewritten)
        thread_sync = _sync_codex_owner_thread(snapshot_id, jsonl_path, target, owner_home)
        return {**result, "linked": False, "historyHome": owner_home,
                "historyPath": target, "forkSessionId": snapshot_id,
                "threadSync": thread_sync}
    try:
        if os.path.commonpath((jsonl_path, owner_home)) == owner_home:
            # Lexical containment is insufficient for legacy symlinks, and
            # hardlinks resolve inside HOME but still alias the live rollout.
            # Detach the alias via atomic replacement, never write its inode.
            if os.path.islink(jsonl_path) or os.stat(jsonl_path).st_nlink > 1:
                result = _materialize_codex_owner_rollout(jsonl_path, jsonl_path, session_id)
                if not result.get("success"):
                    return result
            thread_sync = _sync_codex_owner_thread(session_id, jsonl_path, jsonl_path, owner_home)
            return {
                "success": True,
                "linked": False,
                "historyHome": owner_home,
                "historyPath": jsonl_path,
                "threadSync": thread_sync,
            }
    except ValueError:
        pass

    parts = jsonl_path.split(os.sep)
    try:
        sessions_index = len(parts) - 1 - parts[::-1].index("sessions")
    except ValueError:
        return {"success": False, "error": "Codex history is outside a sessions directory"}
    relative_parts = parts[sessions_index + 1:]
    if not relative_parts or any(part in {"", ".", ".."} for part in relative_parts):
        return {"success": False, "error": "Codex session history path is invalid"}

    owner_sessions = os.path.join(owner_home, "sessions")
    target = os.path.abspath(os.path.join(owner_sessions, *relative_parts))
    if os.path.commonpath((target, owner_sessions)) != owner_sessions:
        return {"success": False, "error": "Codex session history target is invalid"}

    materialized_result = _materialize_codex_owner_rollout(jsonl_path, target, session_id)
    if not materialized_result.get("success"):
        return materialized_result
    thread_sync = _sync_codex_owner_thread(session_id, jsonl_path, target, owner_home)
    return {
        "success": True,
        "linked": False,
        "materialized": bool(materialized_result.get("materialized")),
        "materializedVia": materialized_result.get("materializedVia") or "",
        "historyHome": owner_home,
        "historyPath": target,
        "threadSync": thread_sync,
    }


def _atomic_history_snapshot(source: str, target: str) -> None:
    """Publish an independent, stable copy or leave the old target untouched.

    A live source may append during copying. Never publish the last retry if
    it was still changing: a stale/partial import must not silently launch.
    """
    tmp = f"{target}.tmp-{os.getpid()}-{uuid_mod.uuid4().hex}"
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        for _attempt in range(3):
            before = os.stat(source)
            shutil.copy2(source, tmp)
            after = os.stat(source)
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
            ):
                os.replace(tmp, target)
                return
        raise OSError("Source session history changed while taking snapshot; retry the fork")
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _materialize_codex_owner_rollout(source: str, target: str, session_id: str) -> dict:
    """Refresh an independent snapshot, including legacy hardlink imports."""
    try:
        if os.path.lexists(target):
            if os.path.islink(target):
                if os.path.realpath(target) != os.path.realpath(source):
                    return {"success": False, "error": "Owner Codex history conflicts with the source session"}
            elif not os.path.samefile(target, source):
                existing_summary = _read_codex_rollout_summary(target)
                if str(existing_summary.get("session_id") or "") != session_id:
                    return {"success": False, "error": "Owner Codex history conflicts with the source session"}
        _atomic_history_snapshot(source, target)
        return {"success": True, "materialized": True, "materializedVia": "copy"}
    except OSError as exc:
        return {"success": False, "error": f"Failed to materialize Codex session history: {exc}"}


def _sync_codex_owner_thread(session_id: str, source_jsonl: str, owner_jsonl: str, owner_home: str) -> dict:
    """Copy a Codex thread DB row into owner CODEX_HOME for native resume lookup."""
    owner_db = os.path.join(owner_home, "state_5.sqlite")
    if not os.path.isfile(owner_db):
        return {"success": True, "synced": False, "reason": "owner-db-missing"}

    source_dbs = []
    source_home = _codex_home_for_session_path(source_jsonl)
    if source_home:
        source_dbs.extend(sorted(glob.glob(os.path.join(source_home, "state_*.sqlite"))))
    default_db = os.path.expanduser("~/.codex/state_5.sqlite")
    if default_db not in source_dbs:
        source_dbs.append(default_db)

    source_row = None
    source_columns = None
    for db in source_dbs:
        if not db or not os.path.isfile(db):
            continue
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT * FROM threads WHERE id = ? OR rollout_path = ? LIMIT 1",
                (session_id, source_jsonl),
            ).fetchone()
            if row:
                source_row = dict(row)
                source_columns = [item[1] for item in conn.execute("PRAGMA table_info(threads)").fetchall()]
                conn.close()
                break
            conn.close()
        except sqlite3.Error:
            continue
    try:
        conn = sqlite3.connect(owner_db, timeout=5)
        conn.row_factory = sqlite3.Row
        owner_column_info = conn.execute("PRAGMA table_info(threads)").fetchall()
        owner_columns = [item[1] for item in owner_column_info]
        if "id" not in owner_columns or "rollout_path" not in owner_columns:
            conn.close()
            return {"success": True, "synced": False, "reason": "owner-schema-incompatible"}

        existing_columns = "id, rollout_path, archived" if "archived" in owner_columns else "id, rollout_path"
        existing = conn.execute(f"SELECT {existing_columns} FROM threads WHERE id = ?", (session_id,)).fetchone()
        if existing:
            updates = []
            params = []
            if str(existing["rollout_path"] or "") != owner_jsonl:
                updates.append("rollout_path = ?")
                params.append(owner_jsonl)
            if "archived" in owner_columns and int(existing["archived"] or 0) != 0:
                updates.append("archived = 0")
            if updates:
                params.append(session_id)
                conn.execute(f"UPDATE threads SET {', '.join(updates)} WHERE id = ?", params)
                conn.commit()
                conn.close()
                return {"success": True, "synced": True, "action": "updated-existing-row"}
            conn.close()
            return {"success": True, "synced": False, "reason": "already-present"}

        if source_row and source_columns:
            data = {column: source_row.get(column) for column in owner_columns if column in source_row}
        else:
            data = _minimal_codex_thread_row(session_id, owner_jsonl, owner_column_info)
            if not data:
                conn.close()
                return {"success": True, "synced": False, "reason": "source-thread-missing"}
        data["id"] = session_id
        data["rollout_path"] = owner_jsonl
        columns = list(data.keys())
        placeholders = ",".join(["?"] * len(columns))
        conn.execute(
            f"INSERT INTO threads ({','.join(columns)}) VALUES ({placeholders})",
            [data[column] for column in columns],
        )
        conn.commit()
        conn.close()
        return {"success": True, "synced": True, "action": "inserted"}
    except sqlite3.Error as exc:
        return {"success": True, "synced": False, "reason": f"sqlite-error: {exc}"}


def _minimal_codex_thread_row(session_id: str, owner_jsonl: str, owner_column_info: list) -> dict | None:
    """Build a minimal Codex thread row when only a rollout file is available."""
    try:
        stat = os.stat(owner_jsonl)
    except OSError:
        return None
    now = int(stat.st_mtime or time.time())
    now_ms = int((stat.st_mtime or time.time()) * 1000)
    meta = _read_codex_rollout_summary(owner_jsonl)
    cwd = str(meta.get("cwd") or os.path.dirname(owner_jsonl))
    title = str(meta.get("title") or meta.get("first_user_message") or os.path.basename(cwd) or session_id[:8])[:1000]
    first_user_message = str(meta.get("first_user_message") or title)[:1000]
    values = {
        "id": session_id,
        "rollout_path": owner_jsonl,
        "created_at": now,
        "updated_at": now,
        "source": "cli",
        "model_provider": str(meta.get("model_provider") or "ebill"),
        "cwd": cwd,
        "title": title,
        "sandbox_policy": '{"type":"disabled"}',
        "approval_mode": "never",
        "tokens_used": 0,
        "has_user_event": 1 if first_user_message else 0,
        "archived": 0,
        "archived_at": None,
        "git_sha": None,
        "git_branch": None,
        "git_origin_url": None,
        "cli_version": str(meta.get("cli_version") or _codex_cli_version_for_thread_row()),
        "first_user_message": first_user_message,
        "agent_nickname": None,
        "agent_role": None,
        "memory_mode": "enabled",
        "model": meta.get("model"),
        "reasoning_effort": None,
        "agent_path": None,
        "created_at_ms": now_ms,
        "updated_at_ms": now_ms,
        "thread_source": "user",
        "preview": first_user_message,
        "recency_at": now,
        "recency_at_ms": now_ms,
        "history_mode": "legacy",
    }
    row = {}
    for cid, name, _typ, notnull, default, pk in owner_column_info:
        if name in values:
            row[name] = values[name]
        elif notnull and default is None and not pk:
            return None
    return row


def _read_codex_rollout_summary(path: str) -> dict:
    summary: dict = {}
    try:
        with open(path, encoding="utf-8") as f:
            for index, line in enumerate(f):
                if index > 200:
                    break
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                if obj.get("type") == "session_meta":
                    summary.setdefault("session_id", payload.get("session_id") or payload.get("id"))
                    summary.setdefault("cwd", payload.get("cwd"))
                    summary.setdefault("model", payload.get("model"))
                    summary.setdefault("model_provider", payload.get("model_provider"))
                    summary.setdefault("cli_version", payload.get("cli_version"))
                if payload.get("type") == "user_message" and not summary.get("first_user_message"):
                    summary["first_user_message"] = str(payload.get("message") or "")[:1000]
                if summary.get("cwd") and summary.get("first_user_message"):
                    break
    except OSError:
        pass
    return {k: v for k, v in summary.items() if v}


def _codex_cli_version_for_thread_row() -> str:
    try:
        result = subprocess.run(["codex", "--version"], capture_output=True, text=True, timeout=3)
        if result.returncode == 0:
            return (result.stdout.strip().split()[-1] or "").strip()
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass
    return ""
