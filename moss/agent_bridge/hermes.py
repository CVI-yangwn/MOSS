"""Hermes Agent CLI adapter using native SQLite state.db and exact tmux panes.

Each running Hermes CLI/TUI pane writes a per-terminal breadcrumb under
``<HERMES_HOME>/terminal-sessions/tty-<sanitized-tty>`` identifying its exact
active session_id (updating on /new, /resume, and compression). History and
active turn leases are read directly from ``<HERMES_HOME>/state.db`` in
read-only mode without mutating Hermes's own state.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from .base import (
    AgentCapabilities,
    AgentSession,
    AgentSessionCreate,
    AgentSessionHistory,
    AgentSessionStatus,
    HarnessResult,
)

_PANE = re.compile(r"^%\d+$")
_SANITIZE_TTY = re.compile(r"[^A-Za-z0-9._-]")
_ANSI_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-9;?]*[ -/]*[@-~]|[()][A-Z0-9])")
_RESUME_FLAG_RE = re.compile(r"(?:^|\s)(?:--resume|-r)(?:=|\s+)(['\"]?)([A-Za-z0-9_.:-]+)\1(?:\s|$)")
_NON_CHAT_SUBCOMMANDS = frozenset({
    "gateway", "serve", "dashboard", "acp", "cron", "update", "uninstall",
    "doctor", "status", "sessions", "hooks", "mcp", "plugins", "backup",
    "import", "config", "logs", "auth", "logout", "pairing", "kanban",
    "verify", "security", "insights", "usage", "monitoring", "vault",
    "profile", "completion", "prompt-size", "setup", "model", "moa",
    "fallback", "worktree", "browser", "secrets", "egress", "migrate",
    "codex-runtime", "lsp", "whatsapp", "whatsapp-cloud", "slack", "send",
    "pause", "resume", "webhook", "peer", "portal", "project", "approvals",
    "dump", "debug", "checkpoints", "cloud", "skin", "console", "skills",
    "bundles", "curator", "pets", "clipboard", "journey", "memory", "tools",
    "computer-use", "connectors", "webapp", "desktop", "gui",
})
_TOOL_ALIASES = {
    "terminal": "Bash",
    "read_file": "Read",
    "write_file": "Write",
    "patch": "Edit",
    "search_files": "Grep",
    "web_search": "WebSearch",
    "web_extract": "WebFetch",
    "execute_code": "CodeExec",
    "delegate_task": "Agent",
}
_INTERACTIVE_SOURCES = ("cli", "local", "tui")
_TERMINAL_DELEGATION_STATES = frozenset({
    "completed", "done", "failed", "cancelled", "canceled",
    "interrupted", "error", "stopped", "expired",
})
_ACTIVE_WORKER_STATES = frozenset({
    "running", "queued", "pending", "active", "in_progress",
})

_HISTORY_CACHE: dict[tuple[str, str, int, int, int, int], list[dict]] = {}
_HISTORY_CACHE_MAX = 128

_process_tree_pids = None
_is_agent_process = None
_BOOT_TIME_CACHE: float | None = None


def _strip_ansi(text: str) -> str:
    if not text or ("\x1b" not in text and "\r" not in text):
        return text
    cleaned = _ANSI_RE.sub("", text)
    return cleaned.replace("\r\n", "\n").replace("\r", "")


def default_hermes_home() -> Path:
    raw = (
        os.environ.get("MOSS_HERMES_HOME", "").strip()
        or os.environ.get("HERMES_HOME", "").strip()
        or "~/.hermes"
    )
    return Path(os.path.expanduser(raw))


from ..sessions.processes import is_hermes_process_cmdline
from ..sessions.tooling import find_hermes_bin


def _boot_time() -> float:
    global _BOOT_TIME_CACHE
    if _BOOT_TIME_CACHE is not None:
        return _BOOT_TIME_CACHE
    try:
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                _BOOT_TIME_CACHE = float(line.split()[1])
                return _BOOT_TIME_CACHE
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def _process_start_epoch(pid: int) -> float:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        ticks = int(stat[19])
        hz = os.sysconf("SC_CLK_TCK") or 100
        btime = _boot_time()
        return btime + (ticks / hz) if btime else 0.0
    except (OSError, IndexError, ValueError):
        return 0.0


def _process_env(pid: int) -> dict[str, str]:
    try:
        rows = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        return {
            k.decode(errors="replace"): v.decode(errors="replace")
            for row in rows if b"=" in row
            for k, v in [row.split(b"=", 1)]
        }
    except OSError:
        return {}


def _process_cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().decode("utf-8", errors="replace").replace("\0", " ")
    except OSError:
        return ""


def _resolve_pane_home(pid: int, tree_pids: list[int], env: dict[str, str]) -> Path:
    env_home = (env.get("HERMES_HOME") or "").strip()
    if env_home:
        return Path(os.path.expanduser(env_home))
    scan = [pid] + [p for p in tree_pids if p != pid]
    for p in scan:
        try:
            for fd in Path(f"/proc/{p}/fd").iterdir():
                try:
                    target = str(fd.readlink())
                except OSError:
                    continue
                if target.endswith("/state.db") or target.endswith("/state.db-wal"):
                    return Path(target).parent
        except OSError:
            continue
    return default_hermes_home()


def _sanitize_tty(raw: str) -> str:
    return _SANITIZE_TTY.sub("-", (raw or "").strip().strip("/"))[:120]


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _cmdline_resume_sid(pid: int, tree_pids: list[int]) -> str:
    for p in [pid] + [x for x in tree_pids if x != pid]:
        cmd = _process_cmdline(p)
        if not cmd:
            continue
        match = _RESUME_FLAG_RE.search(cmd)
        if match and match.group(2) and match.group(2).lower() != "latest":
            return match.group(2)
    return ""


def _resolve_pane_session_id(pane: dict, hermes_home: Path, db_sessions: dict[str, dict]) -> str:
    """Resolve the exact Hermes session_id for a live tmux pane."""
    resume_sid = _cmdline_resume_sid(pane["pid"], pane.get("treePids") or [])
    proc_start = _process_start_epoch(pane["pid"])

    # 1. Per-terminal breadcrumb written natively by Hermes CLI/TUI on startup,
    #    /new, /resume, and compression.
    crumbs_dir = hermes_home / "terminal-sessions"
    candidate_files: list[Path] = []
    if pane.get("tty"):
        candidate_files.append(crumbs_dir / f"tty-{_sanitize_tty(pane['tty'])}")
    if pane.get("paneId"):
        candidate_files.append(crumbs_dir / f"tmux_pane-{_sanitize_tty(pane['paneId'])}")

    for path in candidate_files:
        crumb = _read_json(path)
        sid = str(crumb.get("session_id") or "").strip()
        if not sid:
            continue
        ts = crumb.get("ts")
        ts_val = float(ts) if isinstance(ts, (int, float)) else 0.0
        fresh_for_proc = (proc_start <= 0.0) or (ts_val >= proc_start - 2.0)
        if fresh_for_proc or (resume_sid and sid == resume_sid):
            return sid

    # 2. Explicit `--resume <id>` flag before breadcrumb is flushed.
    if resume_sid:
        return resume_sid

    return ""


def _live_panes() -> list[dict]:
    from .. import session_manager as _sm
    proc_tree = _process_tree_pids or _sm._process_tree_pids
    is_agent = _is_agent_process or _sm._is_agent_process
    fmt = "#{session_name}\t#{window_index}\t#{window_id}\t#{pane_id}\t#{pane_pid}\t#{pane_tty}\t#{pane_current_path}"
    try:
        result = subprocess.run(
            ["tmux", "list-panes", "-a", "-F", fmt],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    panes = []
    for line in result.stdout.splitlines() if result.returncode == 0 else []:
        fields = line.split("\t", 6)
        if len(fields) != 7 or not fields[4].isdigit() or not _PANE.fullmatch(fields[3]):
            continue
        name, index, window, pane_id, root_pid, tty, cwd = fields
        tree_pids = proc_tree(int(root_pid))
        pids = [pid for pid in tree_pids if is_agent(pid, "hermes")]
        if not pids:
            continue

        def _score(pid: int) -> tuple[int, float]:
            has_db = 0
            try:
                for fd in Path(f"/proc/{pid}/fd").iterdir():
                    try:
                        if str(fd.readlink()).endswith("/state.db"):
                            has_db = 1
                            break
                    except OSError:
                        continue
            except OSError:
                pass
            return has_db, _process_start_epoch(pid)

        selected_pid = max(pids, key=_score)
        panes.append({
            "name": name,
            "index": index,
            "windowId": window,
            "paneId": pane_id,
            "pid": selected_pid,
            "treePids": tree_pids,
            "tty": tty,
            "cwd": cwd,
        })
    return panes


def _epoch_to_iso(value: float | int | str | None) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return value
    try:
        return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
    except (OSError, ValueError, OverflowError):
        return None


def _open_ro_sqlite(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout = 2000")
        con.execute("PRAGMA query_only = ON")
        return con
    except sqlite3.Error:
        return None


def _read_db_sessions(db_path: Path, extra_sids: set[str] | None = None) -> tuple[dict[str, dict], set[str]]:
    """Read interactive sessions and currently leased (active-turn) session IDs."""
    con = _open_ro_sqlite(db_path)
    if con is None:
        return {}, set()
    sessions: dict[str, dict] = {}
    busy_sids: set[str] = set()
    try:
        cols = {row[1] for row in con.execute("PRAGMA table_info(sessions)").fetchall()}
        if "id" not in cols:
            return {}, set()

        # Active turn leases give an authoritative working/busy signal.
        now = time.time()
        try:
            for row in con.execute(
                "SELECT conversation_id, expires_at FROM session_turn_leases WHERE expires_at > ?",
                (now,),
            ):
                if row["conversation_id"]:
                    busy_sids.add(str(row["conversation_id"]))
        except sqlite3.Error:
            pass
        try:
            for row in con.execute(
                "SELECT session_id FROM compression_locks WHERE expires_at > ?",
                (now,),
            ):
                if row["session_id"]:
                    busy_sids.add(str(row["session_id"]))
        except sqlite3.Error:
            pass
        try:
            for row in con.execute(
                "SELECT origin_session, origin_session_id, parent_session_id, state "
                "FROM async_delegations WHERE completed_at IS NULL"
            ):
                st = str(row["state"] or "").strip().lower()
                if st in _TERMINAL_DELEGATION_STATES:
                    continue
                for col in ("origin_session", "origin_session_id", "parent_session_id"):
                    val = str(row[col] or "").strip()
                    if val:
                        busy_sids.add(val)
        except sqlite3.Error:
            pass
        try:
            for row in con.execute(
                "SELECT session_id, status FROM worker_executions"
            ):
                st = str(row["status"] or "").strip().lower()
                if st in _ACTIVE_WORKER_STATES and row["session_id"]:
                    busy_sids.add(str(row["session_id"]))
        except sqlite3.Error:
            pass

        wanted_cols = [
            c for c in (
                "id", "source", "model", "model_config", "title", "cwd", "started_at", "ended_at",
                "last_activity_at", "message_count", "api_call_count", "input_tokens", "output_tokens",
                "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
                "hidden", "archived",
            ) if c in cols
        ]
        select_sql = f"SELECT {', '.join(wanted_cols)} FROM sessions"
        order_col = "COALESCE(last_activity_at, started_at)" if "last_activity_at" in cols else "started_at"
        where_parts = []
        params: list = []
        if "source" in cols:
            placeholders = ", ".join("?" for _ in _INTERACTIVE_SOURCES)
            if extra_sids:
                extra_ph = ", ".join("?" for _ in extra_sids)
                where_parts.append(f"(source IN ({placeholders}) OR id IN ({extra_ph}))")
                params.extend(_INTERACTIVE_SOURCES)
                params.extend(sorted(extra_sids))
            else:
                where_parts.append(f"source IN ({placeholders})")
                params.extend(_INTERACTIVE_SOURCES)
        if "hidden" in cols:
            if extra_sids:
                extra_ph = ", ".join("?" for _ in extra_sids)
                where_parts.append(f"(COALESCE(hidden, 0) = 0 OR id IN ({extra_ph}))")
                params.extend(sorted(extra_sids))
            else:
                where_parts.append("COALESCE(hidden, 0) = 0")
        if where_parts:
            select_sql += " WHERE " + " AND ".join(where_parts)
        select_sql += f" ORDER BY {order_col} DESC LIMIT 200"

        for row in con.execute(select_sql, params):
            d = dict(row)
            sid = str(d.get("id") or "").strip()
            if sid:
                sessions[sid] = d

        # Fetch last user message preview and latest message timestamp in batch.
        if sessions:
            try:
                mcols = {row[1] for row in con.execute("PRAGMA table_info(messages)").fetchall()}
                active_clause = "AND COALESCE(active, 1) = 1" if "active" in mcols else ""
                summary_clause = "AND COALESCE(_compressed_summary, 0) = 0" if "_compressed_summary" in mcols else ""
                sids_list = list(sessions.keys())
                placeholders = ", ".join("?" for _ in sids_list)
                if "timestamp" in mcols:
                    ts_sql = f"""
                        SELECT session_id, MAX(timestamp) AS max_ts
                        FROM messages
                        WHERE session_id IN ({placeholders}) {active_clause}
                        GROUP BY session_id
                    """
                    for row in con.execute(ts_sql, sids_list):
                        sid = str(row["session_id"])
                        max_ts = row["max_ts"]
                        if max_ts and sid in sessions:
                            cur_ts = float(sessions[sid].get("last_activity_at") or 0.0)
                            if float(max_ts) > cur_ts:
                                sessions[sid]["last_activity_at"] = float(max_ts)
                sql = f"""
                    SELECT m.session_id, m.content
                    FROM messages m
                    JOIN (
                        SELECT session_id, MAX(id) AS max_id
                        FROM messages
                        WHERE session_id IN ({placeholders}) AND role = 'user' {active_clause} {summary_clause}
                        GROUP BY session_id
                    ) latest ON m.id = latest.max_id
                """
                for row in con.execute(sql, sids_list):
                    sid = str(row["session_id"])
                    preview = _extract_text_content(row["content"]).strip()[:200]
                    if preview and sid in sessions:
                        sessions[sid]["_lastUserMessage"] = preview
            except sqlite3.Error:
                pass
    except sqlite3.Error:
        return {}, set()
    finally:
        con.close()
    return sessions, busy_sids


def _extract_text_content(raw) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    return _extract_text_content(parsed)
            except ValueError:
                pass
        return _strip_ansi(raw)
    if isinstance(raw, list):
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.append(_strip_ansi(item))
            elif isinstance(item, dict) and item.get("type") in ("text", "input_text", "output_text"):
                parts.append(_strip_ansi(str(item.get("text") or "")))
        return "\n".join(p for p in parts if p)
    if isinstance(raw, dict):
        return _strip_ansi(str(raw.get("text") or json.dumps(raw, ensure_ascii=False)))
    return str(raw)


def _extract_images_from_content(raw) -> list[str]:
    if not isinstance(raw, str):
        return []
    stripped = raw.strip()
    if not (stripped.startswith("[") and stripped.endswith("]")):
        return []
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    images: list[str] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "image_url":
            url = (item.get("image_url") or {}).get("url") if isinstance(item.get("image_url"), dict) else ""
            if isinstance(url, str) and url.startswith("data:image/"):
                images.append(url)
        elif item.get("type") == "image":
            src = item.get("source") or {}
            if isinstance(src, dict) and src.get("type") == "base64":
                images.append(f"data:{src.get('media_type', 'image/png')};base64,{src.get('data', '')}")
    return images


def _format_tool_args(raw_args) -> str:
    if raw_args is None:
        return "{}"
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            return json.dumps(parsed, ensure_ascii=False)
        except ValueError:
            return raw_args
    try:
        return json.dumps(raw_args, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(raw_args)


def _record_messages(db_path_str: str, sid: str) -> list[dict]:
    """Read Hermes's native SQLite messages for one session."""
    if not db_path_str or not sid or sid.startswith("tmux:"):
        return []
    db_path = Path(db_path_str)
    if not db_path.is_file():
        return []
    try:
        st = db_path.stat()
        wal = db_path.with_name(db_path.name + "-wal")
        wst = wal.stat() if wal.is_file() else None
        cache_key = (
            db_path_str, sid,
            st.st_mtime_ns, st.st_size,
            wst.st_mtime_ns if wst else 0, wst.st_size if wst else 0,
        )
        cached = _HISTORY_CACHE.get(cache_key)
        if cached is not None:
            return [dict(m) for m in cached]
    except OSError:
        cache_key = None

    con = _open_ro_sqlite(db_path)
    if con is None:
        return []
    messages: list[dict] = []
    try:
        mcols = {row[1] for row in con.execute("PRAGMA table_info(messages)").fetchall()}
        wanted = [
            c for c in (
                "id", "role", "content", "tool_call_id", "tool_calls", "tool_name",
                "timestamp", "reasoning", "reasoning_content", "message_uid",
                "active", "compacted", "_compressed_summary",
            ) if c in mcols
        ]
        clauses = ["session_id = ?"]
        if "active" in mcols and "compacted" in mcols:
            # Keep both active turns and compacted historical turns so /compress
            # does not wipe the visible chat scrollback; still skip rewound rows.
            clauses.append("(COALESCE(active, 1) = 1 OR COALESCE(compacted, 0) = 1)")
        elif "active" in mcols:
            clauses.append("COALESCE(active, 1) = 1")
        sql = f"SELECT {', '.join(wanted)} FROM messages WHERE {' AND '.join(clauses)} ORDER BY id ASC"
        for row in con.execute(sql, (sid,)):
            d = dict(row)
            role = str(d.get("role") or "").lower()
            if role not in ("user", "assistant", "tool"):
                continue
            stamp = _epoch_to_iso(d.get("timestamp"))
            uid = str(d.get("message_uid") or f"hermes:{sid}:{d.get('id')}")
            raw_content = d.get("content")
            text = _extract_text_content(raw_content)

            if d.get("_compressed_summary"):
                if not text:
                    continue
                summary_headline = "🗜️ 上下文已压缩（已生成摘要并写入当前上下文）"
                messages.append({
                    "role": "assistant",
                    "content": summary_headline,
                    "parts": [
                        {"type": "text", "text": summary_headline},
                        {"type": "thinking", "text": text},
                    ],
                    "uuid": uid,
                    "timestamp": stamp,
                    "isCompactionSummary": True,
                })
                continue

            if role == "user":
                images = _extract_images_from_content(raw_content)
                if not text and not images:
                    continue
                msg: dict = {"role": "user", "content": text, "uuid": uid, "timestamp": stamp}
                if images:
                    msg["images"] = images
                messages.append(msg)
                continue

            if role == "tool":
                tname = str(d.get("tool_name") or "")
                messages.append({
                    "role": "tool_result",
                    "uuid": uid,
                    "toolUseId": str(d.get("tool_call_id") or ""),
                    "toolName": _TOOL_ALIASES.get(tname, tname),
                    "content": text,
                    "timestamp": stamp,
                })
                continue

            # assistant
            reasoning = _strip_ansi(str(d.get("reasoning") or d.get("reasoning_content") or "").strip())
            calls = []
            raw_calls = d.get("tool_calls")
            if isinstance(raw_calls, str) and raw_calls.strip():
                try:
                    parsed = json.loads(raw_calls)
                    if isinstance(parsed, list):
                        calls = parsed
                except ValueError:
                    calls = []
            elif isinstance(raw_calls, list):
                calls = raw_calls

            msg = {"role": "assistant", "content": text, "uuid": uid, "timestamp": stamp}
            if reasoning or calls:
                parts: list[dict] = []
                if reasoning:
                    parts.append({"type": "thinking", "text": reasoning})
                if text:
                    parts.append({"type": "text", "text": text})
                for idx, call in enumerate(calls):
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
                    raw_name = str(fn.get("name") or call.get("name") or "")
                    if not raw_name:
                        continue
                    call_id = str(call.get("id") or call.get("call_id") or f"{uid}:tool:{idx}")
                    raw_args = fn.get("arguments") if "arguments" in fn else call.get("arguments") or call.get("args")
                    parts.append({
                        "type": "tool_use",
                        "id": call_id,
                        "name": _TOOL_ALIASES.get(raw_name, raw_name),
                        "inputSummary": _format_tool_args(raw_args),
                    })
                if parts:
                    msg["parts"] = parts
            if not text and not msg.get("parts"):
                continue
            messages.append(msg)
    except sqlite3.Error:
        return []
    finally:
        con.close()

    if cache_key is not None:
        if len(_HISTORY_CACHE) >= _HISTORY_CACHE_MAX:
            _HISTORY_CACHE.pop(next(iter(_HISTORY_CACHE)))
        _HISTORY_CACHE[cache_key] = [dict(m) for m in messages]
    return messages


def is_session_turn_active(db_path_str: str, sid: str) -> bool:
    """Return True if Hermes currently holds an unexpired turn lease or compression lock for ``sid``."""
    if not db_path_str or not sid or sid.startswith("tmux:"):
        return False
    con = _open_ro_sqlite(Path(db_path_str))
    if con is None:
        return False
    now = time.time()
    try:
        try:
            row = con.execute(
                "SELECT 1 FROM session_turn_leases WHERE conversation_id = ? AND expires_at > ? LIMIT 1",
                (sid, now),
            ).fetchone()
            if row is not None:
                return True
        except sqlite3.Error:
            pass
        try:
            row = con.execute(
                "SELECT 1 FROM compression_locks WHERE session_id = ? AND expires_at > ? LIMIT 1",
                (sid, now),
            ).fetchone()
            if row is not None:
                return True
        except sqlite3.Error:
            pass
        return False
    finally:
        con.close()


def hermes_background_activity(db_path_str: str, sid: str, pid: int = 0) -> dict:
    """Inspect active Hermes compression locks, async subagent delegations, and worker runs."""
    result = {"compressing": False, "subagents": 0, "background": 0, "detail": ""}
    if not db_path_str or not sid or sid.startswith("tmux:"):
        return result
    con = _open_ro_sqlite(Path(db_path_str))
    if con is None:
        return result
    now = time.time()
    try:
        try:
            row = con.execute(
                "SELECT 1 FROM compression_locks WHERE session_id = ? AND expires_at > ? LIMIT 1",
                (sid, now),
            ).fetchone()
            if row is not None:
                result["compressing"] = True
        except sqlite3.Error:
            pass
        try:
            rows = con.execute(
                "SELECT state FROM async_delegations "
                "WHERE completed_at IS NULL AND (origin_session = ? OR origin_session_id = ? OR parent_session_id = ?)",
                (sid, sid, sid),
            ).fetchall()
            result["subagents"] = sum(
                1 for r in rows if str(r["state"] or "").strip().lower() not in _TERMINAL_DELEGATION_STATES
            )
        except sqlite3.Error:
            pass
        try:
            rows = con.execute(
                "SELECT status FROM worker_executions WHERE session_id = ?",
                (sid,),
            ).fetchall()
            result["background"] = sum(
                1 for r in rows if str(r["status"] or "").strip().lower() in _ACTIVE_WORKER_STATES
            )
        except sqlite3.Error:
            pass
    finally:
        con.close()

    parts = []
    if result["compressing"]:
        parts.append("Compressing context...")
    if result["subagents"]:
        parts.append(f"{result['subagents']} subagent(s) running")
    if result["background"]:
        parts.append(f"{result['background']} background task(s) running")
    result["detail"] = " · ".join(parts)
    return result


def session_hook_stamp() -> int | None:
    """Lightweight mtime signature for discovery cache invalidation."""
    home = default_hermes_home()
    stamps = []
    for path in (home / "terminal-sessions", home / "state.db-wal", home / "state.db"):
        try:
            stamps.append(path.stat().st_mtime_ns)
        except OSError:
            continue
    return hash(tuple(stamps)) if stamps else None


def discover_skills(session: AgentSession) -> list[dict]:
    """List Hermes skills from the session's HERMES_HOME and workspace."""
    from ..sessions.skills import _parse_skill_frontmatter

    env = _process_env(session.raw.get("pid", 0)) if session.alive else {}
    hermes_home = Path(os.path.expanduser(env["HERMES_HOME"])) if env.get("HERMES_HOME") else (
        Path(str(session.raw.get("hermesHome"))) if session.raw.get("hermesHome") else default_hermes_home()
    )
    roots: list[Path] = []
    if session.cwd:
        roots.append(Path(session.cwd) / ".agents" / "skills")
        roots.append(Path(session.cwd) / ".claude" / "skills")
    roots.append(hermes_home / "skills")

    result: list[dict] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            skill_files = sorted(root.rglob("SKILL.md"))
        except OSError:
            continue
        for file in skill_files:
            meta = _parse_skill_frontmatter(str(file)) or {}
            name = str(meta.get("name") or file.parent.name)
            if name in seen or not re.fullmatch(r"[A-Za-z0-9][\w-]*", name):
                continue
            if str(meta.get("user-invocable", "")).lower() == "false":
                continue
            seen.add(name)
            result.append({
                "name": name,
                "cmd": "/" + name,
                "desc": meta.get("description", ""),
                "type": "skill",
            })
    return result


def _build_session(
    sid: str,
    db_row: dict | None,
    db_path: Path,
    hermes_home: Path,
    *,
    pane: dict | None = None,
    env: dict[str, str] | None = None,
    busy: bool = False,
) -> AgentSession:
    env = env or {}
    row = db_row or {}
    pending = sid.startswith("tmux:hermes:")
    cwd = str((pane or {}).get("cwd") or row.get("cwd") or "")
    model = str(row.get("model") or env.get("MOSS_HERMES_MODEL") or env.get("HERMES_INFERENCE_MODEL") or "")
    last_ts = _epoch_to_iso(row.get("last_activity_at") or row.get("started_at"))
    if not last_ts and pane:
        last_ts = datetime.now(timezone.utc).isoformat()
    input_tokens = int(row.get("input_tokens") or 0)
    cache_read = int(row.get("cache_read_tokens") or 0)
    output_tokens = int(row.get("output_tokens") or 0)
    api_calls = int(row.get("api_call_count") or 0)
    model_cfg: dict = {}
    raw_mc = row.get("model_config")
    if isinstance(raw_mc, str) and raw_mc.strip():
        try:
            parsed_mc = json.loads(raw_mc)
            if isinstance(parsed_mc, dict):
                model_cfg = parsed_mc
        except ValueError:
            pass
    elif isinstance(raw_mc, dict):
        model_cfg = raw_mc
    # Hermes stores cumulative session totals in input_tokens/cache_read_tokens,
    # whereas model_config._usage_anchor.prompt_tokens holds the latest turn's
    # actual context size (matching Hermes's own status bar).
    anchor = model_cfg.get("_usage_anchor") if isinstance(model_cfg.get("_usage_anchor"), dict) else {}
    anchor_prompt = int(anchor.get("prompt_tokens") or 0)
    if anchor_prompt > 0:
        context_tokens = anchor_prompt
    elif api_calls <= 1 and (input_tokens or cache_read):
        context_tokens = input_tokens + cache_read
    else:
        context_tokens = 0
    explicit_window = 0
    for key in ("context_length", "context_window", "contextWindow", "max_context_tokens"):
        val = model_cfg.get(key)
        if isinstance(val, int) and val > 0:
            explicit_window = val
            break
    msg_count = int(row.get("message_count") or 0)
    agent_state = "working" if busy else "idle"

    raw: dict = {
        "cwdShort": os.path.basename(cwd.rstrip("/")) if cwd else "",
        "hasHistory": bool(not pending and db_path.is_file() and (msg_count > 0 or bool(row))),
        "model": model,
        "pendingThread": pending,
        "agentState": agent_state,
        "hermesDbPath": str(db_path),
        "hermesHome": str(hermes_home),
        "jsonlPath": str(db_path),  # allows generic history/converter paths to find the store
        "waiting": {"waiting": False, "kind": ""},
    }
    if model or context_tokens or output_tokens:
        status_line: dict = {
            "model": model,
            "contextTokens": context_tokens,
            "outputTokens": output_tokens,
            "updatedAt": last_ts,
        }
        if context_tokens > 0:
            from ..session_status import _clamp_percent, infer_model_context_window
            if explicit_window > 0:
                window, source = explicit_window, "hermes"
            else:
                window, source = infer_model_context_window(model)
            status_line.update({
                "contextWindow": window,
                "contextPercent": _clamp_percent(context_tokens, window),
                "windowSource": source,
            })
        raw["statusLine"] = status_line
    if row.get("_lastUserMessage"):
        raw["lastUserMessage"] = row["_lastUserMessage"]
    if pane:
        raw.update({
            "pid": pane["pid"],
            "tmuxWindowId": pane["windowId"],
            "tmuxPaneId": pane["paneId"],
            "inTmux": f"{pane['name']}:{pane['index']}",
        })
    title = str(row.get("title") or os.path.basename(cwd.rstrip("/")) or "Hermes")
    status = ("running" if busy else "idle") if pane else "history_only"
    owner_uid = env.get("CC_OWNER_USER_ID") or None
    owner_name = env.get("CC_OWNER_USERNAME") or None
    if not owner_uid:
        try:
            from ..ownership import get_session_owner, get_tmux_owner
            rec = get_session_owner(sid) or (get_tmux_owner(str(pane["name"])) if pane and pane.get("name") else None)
            if isinstance(rec, dict) and rec.get("user_id"):
                owner_uid = str(rec["user_id"])
                owner_name = str(rec.get("username") or "") or owner_name
        except Exception:  # noqa: BLE001
            pass
    return AgentSession(
        harness="hermes",
        session_id=sid,
        cwd=cwd,
        alive=bool(pane),
        status=status,
        title=title,
        tmux_session=raw.get("inTmux"),
        owner_user_id=owner_uid,
        owner_username=owner_name,
        last_activity=last_ts,
        capabilities=HermesHarness.capabilities,
        message_count=msg_count,
        raw=raw,
    )


class HermesHarness:
    name = "hermes"
    capabilities = AgentCapabilities(history=True, resume=True, summary=True, stream=False, fork=False)

    def discover_sessions(self) -> list[AgentSession]:
        panes = _live_panes()
        pane_meta: list[tuple[dict, dict[str, str], Path]] = []
        homes: dict[Path, set[str]] = {default_hermes_home(): set()}
        for pane in panes:
            env = _process_env(pane["pid"])
            home = _resolve_pane_home(pane["pid"], pane.get("treePids") or [], env)
            homes.setdefault(home, set())
            pane_meta.append((pane, env, home))

        # Pre-collect explicit breadcrumb / cmdline session ids so they are always
        # included even if their `source` column is non-standard.
        for pane, _env, home in pane_meta:
            sid = _resolve_pane_session_id(pane, home, {})
            if sid:
                homes[home].add(sid)

        db_by_home: dict[Path, tuple[dict[str, dict], set[str]]] = {}
        for home, extra_sids in homes.items():
            db_by_home[home] = _read_db_sessions(home / "state.db", extra_sids=extra_sids)

        result: dict[str, AgentSession] = {}
        # 1. History sessions from each known state.db.
        for home, (rows, busy_sids) in db_by_home.items():
            db_path = home / "state.db"
            for sid, row in rows.items():
                result[sid] = _build_session(sid, row, db_path, home, pane=None, busy=sid in busy_sids)

        # 2. Live tmux panes overlay (exact breadcrumb / resume / pending pane ID).
        for pane, env, home in pane_meta:
            rows, busy_sids = db_by_home.get(home, ({}, set()))
            sid = _resolve_pane_session_id(pane, home, rows)
            if not sid:
                sid = f"tmux:hermes:{pane['paneId']}"
            db_row = rows.get(sid)
            result[sid] = _build_session(
                sid, db_row, home / "state.db", home,
                pane=pane, env=env, busy=sid in busy_sids,
            )
        return list(result.values())

    def get_session(self, session_id: str) -> AgentSession | None:
        return next((s for s in self.discover_sessions() if s.session_id == session_id), None)

    def create_session(self, spec: AgentSessionCreate) -> HarnessResult:
        from ..sessions.tmux_launch import create_tmux_session
        if spec.headless:
            return HarnessResult(False, error="Use hermes in tmux; MOSS headless mode is not available for this adapter")
        if spec.fork_session_id:
            return HarnessResult(False, error="Hermes native fork is not supported yet; use fast cross-harness fork context handoff instead")
        extra_kwargs = {"manager_url": spec.manager_url or None}
        if spec.model:
            extra_kwargs["model"] = spec.model
        result = create_tmux_session(
            spec.name, spec.cwd, spec.resume_session_id, spec.dangerous,
            "hermes", spec.owner_user_id, spec.owner_username, spec.prompt,
            **extra_kwargs,
        )
        if result.get("success"):
            try:
                info = subprocess.run(
                    ["tmux", "display-message", "-p", "-t", result["name"],
                     "#{pane_id}\t#{window_id}\t#{window_index}"],
                    capture_output=True, text=True, timeout=3, check=True,
                )
                pane, window, index = info.stdout.strip().split("\t")
                result.update({
                    "sessionId": spec.resume_session_id or f"tmux:hermes:{pane}",
                    "tmuxPaneId": pane,
                    "tmuxWindowId": window,
                    "tmuxSession": f"{result['name']}:{index}",
                    "pendingThread": not bool(spec.resume_session_id),
                })
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                from ..sessions.tmux_sessions import kill_tmux_session
                kill_tmux_session(result["name"])
                return HarnessResult(False, error=f"Hermes pane identity unavailable: {exc}")
        return HarnessResult(bool(result.get("success")), result, str(result.get("error") or ""))

    def get_history(self, session_id: str, limit: int = 200, offset: int = 0) -> AgentSessionHistory | None:
        session = self.get_session(session_id)
        if not session:
            return None
        db_path = str(session.raw.get("hermesDbPath") or (default_hermes_home() / "state.db"))
        messages = _record_messages(db_path, session_id)
        end = max(0, len(messages) - max(0, offset))
        start = max(0, end - limit) if limit > 0 else 0
        return AgentSessionHistory(session_id, "hermes", session.cwd, messages[start:end], start > 0)

    def _live_session(self, session_id: str) -> AgentSession | None:
        session = self.get_session(session_id)
        return session if session and session.alive and session.raw.get("tmuxPaneId") else None

    def send_message(self, session_id: str, message: str) -> HarnessResult:
        from ..sessions.tmux_input import send_tmux_prompt
        session = self._live_session(session_id)
        if not session:
            return HarnessResult(False, error="Conversation is no longer active in its hermes pane")
        if not (message or "").strip():
            return HarnessResult(False, error="Empty message")
        result = send_tmux_prompt(session.raw["tmuxPaneId"], message)
        return HarnessResult(bool(result.get("success")), result, str(result.get("error") or ""))

    def interrupt(self, session_id: str) -> HarnessResult:
        session = self._live_session(session_id)
        if not session:
            return HarnessResult(False, error="Conversation is no longer active in its hermes pane")
        try:
            subprocess.run(
                ["tmux", "send-keys", "-t", session.raw["tmuxPaneId"], "C-c"],
                capture_output=True, text=True, timeout=3, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return HarnessResult(False, error=str(exc))
        return HarnessResult(True, {"harness": "hermes", "tmuxSession": session.tmux_session})

    def kill_session(self, session_id: str) -> HarnessResult:
        session = self._live_session(session_id)
        if not session:
            return HarnessResult(False, error="Conversation is no longer active in its hermes pane")
        try:
            subprocess.run(
                ["tmux", "kill-pane", "-t", session.raw["tmuxPaneId"]],
                capture_output=True, text=True, timeout=3, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return HarnessResult(False, error=str(exc))
        return HarnessResult(True, {"harness": "hermes"})

    def get_status(self, session_id: str) -> AgentSessionStatus | None:
        session = self.get_session(session_id)
        if not session:
            return None
        waiting = session.raw.get("waiting") or {"waiting": False}
        if session.alive:
            from ..sessions.pane_state import check_tmux_waiting
            screen = check_tmux_waiting("hermes:" + session_id, session.raw["tmuxPaneId"])
            if screen and screen.get("waiting"):
                waiting = dict(screen)
        status = "waiting_for_input" if waiting.get("waiting") else session.status
        return AgentSessionStatus(session_id, "hermes", status, waiting, session.tmux_session)
