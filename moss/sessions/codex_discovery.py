"""Discovering Codex sessions and binding them to tmux panes."""

import glob
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

from ..session_status import codex_status
from .ids import _validate_session_id
from .processes import (
    _agent_types_by_tty,
    _codex_agent_pid_from_pane,
    _detect_agent_type_on_tty,
    _process_start_epoch,
    _process_tree_pids,
)
from .codex_common import (
    _codex_model_from_tmux_footer,
    _codex_session_dirs,
    _codex_thread_models,
    _owner_isolated_home,
)
from .codex_history import parse_codex_history


CODEX_DISCOVERY_CACHE_TTL = float(os.environ.get("MOSS_CODEX_DISCOVERY_CACHE_TTL", "120"))


CODEX_TAIL_SCAN_BYTES = int(os.environ.get("MOSS_CODEX_TAIL_SCAN_BYTES", str(512 * 1024)))
_CODEX_TAIL_CACHE: dict[str, tuple[tuple[int, int], tuple[int, str, str, str]]] = {}
_CODEX_TAIL_CACHE_LOCK = threading.Lock()


def _is_codex_session_alive(jsonl_path: str) -> bool:
    """Check if a Codex session is alive by finding a running codex process with matching cwd."""
    try:
        with open(jsonl_path) as f:
            first_line = f.readline().strip()
        if not first_line:
            return False
        meta = json.loads(first_line)
        session_cwd = meta.get("payload", {}).get("cwd", "")
        if not session_cwd:
            mtime = os.path.getmtime(jsonl_path)
            return (time.time() - mtime) < 60

        session_cwd_real = os.path.realpath(session_cwd)
        for pid_dir in glob.glob("/proc/[0-9]*"):
            try:
                with open(os.path.join(pid_dir, "cmdline"), "rb") as f:
                    cmdline = f.read().decode("utf-8", errors="replace").lower()
                if "codex" not in cmdline:
                    continue
                proc_cwd = os.path.realpath(os.readlink(os.path.join(pid_dir, "cwd")))
                if proc_cwd == session_cwd_real:
                    return True
            except (OSError, PermissionError):
                continue
        mtime = os.path.getmtime(jsonl_path)
        return (time.time() - mtime) < 120
    except (OSError, json.JSONDecodeError):
        return False


def _discover_orphan_codex_sessions(known_sids: set[str], codex_home: str) -> list[dict]:
    """Find Codex sessions from history.jsonl that have no JSONL rollout file.

    Codex 0.142+ may start a new session_id in the same TUI after task_complete
    without creating a new rollout JSONL. These sessions only appear in history.jsonl.
    """
    history_file = os.path.join(codex_home, "history.jsonl")
    shell_snapshots_dir = os.path.join(codex_home, "shell_snapshots")
    if not os.path.isfile(history_file):
        return []
    orphans: dict[str, dict] = {}
    try:
        with open(history_file) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = obj.get("session_id", "")
                if not sid or sid in known_sids:
                    continue
                ts = obj.get("ts", 0)
                text = obj.get("text", "")
                if sid not in orphans:
                    orphans[sid] = {
                        "sessionId": sid,
                        "cwd": "",
                        "cwdShort": "",
                        "startedAt": "",
                        "alive": False,
                        "kind": "codex",
                        "messageCount": 0,
                        "lastActivity": "",
                        "lastUserMessage": "",
                        "hasHistory": False,
                        "jsonlPath": "",
                        "inTmux": None,
                    }
                entry = orphans[sid]
                entry["messageCount"] += 1
                entry["lastUserMessage"] = text[:120]
                from datetime import datetime, timezone
                ts_iso = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                if not entry["startedAt"]:
                    entry["startedAt"] = ts_iso
                entry["lastActivity"] = ts_iso
    except OSError:
        pass

    # Try to find cwd from shell_snapshots
    for sid, entry in orphans.items():
        snapshot = os.path.join(shell_snapshots_dir, f"{sid}.*")
        matches = glob.glob(snapshot)
        if matches:
            try:
                with open(matches[0]) as f:
                    for line in f:
                        if line.startswith("cd "):
                            cwd = line[3:].strip().strip("'\"")
                            entry["cwd"] = cwd
                            parts = [p for p in cwd.split("/") if p]
                            entry["cwdShort"] = parts[-1] if parts else cwd
                            break
            except OSError:
                pass

    return list(orphans.values())


def _codex_history_index(codex_home: str) -> dict[str, dict]:
    """Index history.jsonl prompts by session id for JSONL formats without user events."""
    history_file = os.path.join(codex_home, "history.jsonl")
    index: dict[str, dict] = {}
    if not os.path.isfile(history_file):
        return index
    try:
        with open(history_file) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = obj.get("session_id", "")
                if not sid:
                    continue
                entry = index.setdefault(sid, {"messageCount": 0, "lastUserMessage": "", "lastTs": 0})
                entry["messageCount"] += 1
                entry["lastUserMessage"] = (obj.get("text") or "")[:120]
                entry["lastTs"] = max(int(obj.get("ts") or 0), int(entry.get("lastTs") or 0))
    except OSError:
        pass
    return index


def _dedupe_codex_sessions(sessions: list[dict]) -> list[dict]:
    """Collapse rollouts exposed through multiple Codex homes by session ID.

    The same session can exist in the stale global ~/.codex and in a live
    per-owner isolated CODEX_HOME. Keep the live copy: a real file beats a
    compatibility symlink, an owner-isolated home beats the global rollout, a
    newer JSONL mtime beats an old one, and the newest activity wins ties.
    """
    unique: dict[str, dict] = {}
    anonymous: list[dict] = []
    for session in sessions:
        sid = str(session.get("sessionId") or "")
        if not sid:
            anonymous.append(session)
            continue
        previous = unique.get(sid)
        if previous is None:
            unique[sid] = session
            continue
        if _prefer_codex_session(session, previous):
            unique[sid] = session
    return list(unique.values()) + anonymous


def _prefer_codex_session(candidate: dict, current: dict) -> bool:
    """True when candidate is a more live copy of the same Codex thread."""
    def snapshot(session: dict) -> tuple[float, bool, bool, str]:
        path = str(session.get("jsonlPath") or "")
        mtime = -1.0
        try:
            mtime = os.path.getmtime(path) if path else -1.0
        except OSError:
            pass
        real_file = bool(path) and not os.path.islink(path)
        isolated = _owner_isolated_home(path)
        activity = str(session.get("lastActivity") or session.get("startedAt") or "")
        return (mtime, real_file, isolated, activity)

    c_mtime, c_real, c_isolated, c_activity = snapshot(candidate)
    p_mtime, p_real, p_isolated, p_activity = snapshot(current)

    # A real rollout beats a compatibility symlink (both point at the same data,
    # but the source path keeps future resume preflights deterministic).
    if c_real != p_real:
        return c_real
    # The owner-isolated copy is the one a resumed session actually writes.
    if c_isolated != p_isolated:
        return c_isolated
    # Significantly newer mtime means the live agent appended to this copy.
    if c_mtime > 0 and p_mtime > 0 and c_mtime > p_mtime + 30:
        return True
    return bool(c_activity) and c_activity > p_activity


def _codex_tail_info(jsonl_path: str) -> tuple[int, str, str, str]:
    """Read tail of Codex JSONL for message metadata and latest model."""
    try:
        stat = os.stat(jsonl_path)
        signature = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return 0, "", "", ""
    with _CODEX_TAIL_CACHE_LOCK:
        cached = _CODEX_TAIL_CACHE.get(jsonl_path)
        if cached and cached[0] == signature:
            return cached[1]

    msg_count = 0
    last_user_msg = ""
    last_ts = ""
    last_model = ""
    try:
        fsize = stat.st_size
        tail_bytes = min(fsize, max(64 * 1024, CODEX_TAIL_SCAN_BYTES))
        with open(jsonl_path, "rb") as f:
            if fsize > tail_bytes:
                f.seek(fsize - tail_bytes)
                f.readline()
            tail = f.read().decode("utf-8", errors="replace")
        for line in tail.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = obj.get("payload", {}) if isinstance(obj.get("payload"), dict) else {}
            model = payload.get("model") or payload.get("model_id") or payload.get("modelName")
            if model:
                last_model = str(model)
            if obj.get("type") == "event_msg":
                pt = obj.get("payload", {}).get("type")
                if pt == "user_message":
                    msg_count += 1
                    last_user_msg = obj["payload"].get("message", "")[:120]
                    last_ts = obj.get("timestamp", "")
                elif pt == "agent_message":
                    last_ts = obj.get("timestamp", "")
            elif obj.get("type") == "response_item":
                payload = obj.get("payload", {})
                if payload.get("type") == "message":
                    role = payload.get("role")
                    content = payload.get("content", [])
                    texts = []
                    if isinstance(content, str):
                        texts = [content]
                    elif isinstance(content, list):
                        texts = [
                            c.get("text", "")
                            for c in content
                            if isinstance(c, dict) and c.get("type") in ("input_text", "output_text")
                        ]
                    text = "\n".join(t for t in texts if t)
                    if role == "user":
                        msg_count += 1
                        if text:
                            last_user_msg = text[:120]
                        last_ts = obj.get("timestamp", "")
                    elif role == "assistant":
                        last_ts = obj.get("timestamp", "")
    except OSError:
        pass
    result = (msg_count, last_user_msg, last_ts, last_model)
    with _CODEX_TAIL_CACHE_LOCK:
        if len(_CODEX_TAIL_CACHE) >= 2048:
            _CODEX_TAIL_CACHE.clear()
        _CODEX_TAIL_CACHE[jsonl_path] = (signature, result)
    return result


# "GPT-6-Sol high Fast · cwd · title": model, effort, optional flags, then " · ".
_CODEX_FOOTER_RE = re.compile(
    r"^\s*(?:gpt|o\d|claude|gemini|deepseek)[A-Za-z0-9._-]*\s+(?:default|none|minimal|low|medium|high|xhigh|max|ultra)(?:\s+\w+)*\s+·\s+",
    re.IGNORECASE,
)


def _codex_footer_title(target: str) -> str:
    """Thread title in the Codex status footer ("MODEL effort · cwd · title"), '' when absent."""
    try:
        out = subprocess.run(["tmux", "capture-pane", "-t", target, "-p", "-J", "-S", "-12"],
                             capture_output=True, text=True, timeout=3).stdout or ""
    except Exception:  # noqa: BLE001 - a pane read must never abort discovery
        return ""
    lines = out.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if not _CODEX_FOOTER_RE.match(lines[i]):
            continue
        text = lines[i]
        if text.count(" · ") < 2 and i + 1 < len(lines):
            # A narrow pane breaks the footer itself: "MODEL · /path/" + "rest · title".
            text = text.rstrip() + lines[i + 1].strip()
        parts = [p.strip() for p in text.split(" · ")]
        if len(parts) < 3:
            return ""
        title = parts[2].strip()
        # Codex can wrap a long title across several terminal rows.
        for line in lines[i + 1:]:
            continuation = line.strip()
            if not continuation or continuation.startswith(("←", "?", "⚠", "›", "•", "■")) \
                    or " · " in continuation:
                break
            title += continuation
        return title
    return ""


def _codex_pane_has_empty_thread(target: str) -> bool:
    """Recognize Codex's blank welcome screen before its first rollout write.

    /new and /clear allocate a thread immediately, but do not persist a JSONL
    until the first user turn. Resume argv and old open rollouts cannot name
    that blank thread. Require the welcome header and a sole empty composer;
    an idle prompt alone is also present after every completed conversation.
    """
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", target, "-p", "-J"],
            capture_output=True, text=True, timeout=3,
        )
    except Exception:  # A failed optional pane read must not abort discovery.
        return False
    if result.returncode != 0:
        return False
    screen = result.stdout or ""
    headers = list(re.finditer(r"^\s*>_ OpenAI Codex\b", screen, re.M))
    if not headers:
        return False
    welcome = screen[headers[-1].start():]
    prompts = [p.strip() for p in re.findall(r"^\s*›\s+([^\n]+)", welcome, re.M)]
    return (prompts == ["Ask Codex to do anything"]
            and not re.search(r"^\s*[•■]\s", welcome, re.M))


def _codex_thread_names(codex_home: str) -> dict[str, list[str]]:
    """thread_name -> ids, from Codex's own session_index.jsonl (latest name per id wins)."""
    latest: dict[str, str] = {}
    try:
        with open(os.path.join(codex_home, "session_index.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("id") and row.get("thread_name"):
                    latest[str(row["id"])] = str(row["thread_name"]).strip()
    except OSError:
        return {}
    names: dict[str, list[str]] = {}
    for sid, name in latest.items():
        names.setdefault(name, []).append(sid)
    return names


def _codex_home_of_pane(pane_pid: int) -> str:
    """CODEX_HOME the pane's Codex runs with (its default when unset)."""
    for pid in [pane_pid] + _process_tree_pids(pane_pid)[:20]:
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                for item in f.read().split(b"\0"):
                    if item.startswith(b"CODEX_HOME="):
                        return item[11:].decode("utf-8", "replace")
        except OSError:
            continue
    return os.path.expanduser("~/.codex")


def _codex_id_from_footer(target: str, pane_pid: int) -> str | None:
    """The thread a Codex pane shows, read from what Codex itself prints in its footer.

    The footer carries the thread title, and Codex's session_index maps that title
    to the thread id, so this names the conversation without any guessing. A long
    title can be cut with "…"; a title shared by two threads is not used.
    """
    title = _codex_footer_title(target)
    if not title:
        return None
    names = _codex_thread_names(_codex_home_of_pane(pane_pid))
    ids = names.get(title)
    if ids is None and title.endswith("…"):
        stem = title[:-1].rstrip()
        ids = [i for name, group in names.items() if name.startswith(stem) for i in group] if stem else None
    return ids[0] if ids and len(ids) == 1 else None


def _codex_id_from_visible_history(target: str, pane_pid: int, sessions: list[dict]) -> str | None:
    """Resolve duplicate fork titles only when the current screen names one transcript."""
    title = _codex_footer_title(target)
    if not title:
        return None
    names = _codex_thread_names(_codex_home_of_pane(pane_pid))
    ids = names.get(title)
    if ids is None and title.endswith("…"):
        stem = title[:-1].rstrip()
        ids = [sid for name, group in names.items() if name.startswith(stem) for sid in group] if stem else None
    if not ids or not 2 <= len(ids) <= 8:
        return None
    try:
        pane = subprocess.run(["tmux", "capture-pane", "-t", target, "-p", "-J"],
                              capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if pane.returncode != 0:
        return None
    screen = re.sub(r"\s+", "", pane.stdout or "")
    paths = {s.get("sessionId"): s.get("jsonlPath") for s in sessions}
    matches = []
    for sid in ids:
        path = paths.get(sid)
        if not path:
            continue
        try:
            messages = parse_codex_history(path, limit=20)
        except (OSError, ValueError):
            continue
        # Use only the latest assistant reply; inherited parent turns cannot
        # distinguish a just-forked child from its parent.
        reply = next((m for m in reversed(messages) if m.get("role") == "assistant"
                      and any(p.get("type") == "text" for p in m.get("parts") or [])), None)
        if not reply:
            continue
        lines = [line for p in reply.get("parts") or [] if p.get("type") == "text"
                 for line in (p.get("text") or "").splitlines()]
        snippets = [re.sub(r"\s+", "", re.sub(r"[*`_]", "", line)) for line in lines]
        snippets = [line for line in snippets if len(line) >= 32]
        if any(snippet[:60] in screen for snippet in snippets):
            matches.append(sid)
    return matches[0] if len(matches) == 1 else None


def _codex_id_from_pane_hook(pane_id: str, pane_pid: int, sessions: list[dict]) -> str | None:
    """Accept a hook identity only for this live pane and Codex process."""
    if not re.fullmatch(r"%[0-9]+", pane_id or "") or pane_pid <= 0:
        return None
    record_path = Path.home() / ".moss" / "session_hooks" / "codex_panes" / f"{pane_id[1:]}.json"
    try:
        record = json.loads(record_path.read_text(encoding="utf-8"))
        sid = record.get("session_id")
        if record.get("pane_id") != pane_id or sid not in {s.get("sessionId") for s in sessions}:
            return None
        stamp = _iso_epoch(record.get("ts"))
        if not stamp:
            return None
        home = os.path.realpath(str(record.get("codex_home") or ""))
        if home != os.path.realpath(_codex_home_of_pane(pane_pid)):
            return None
        # Fork may create a child rollout without firing SessionStart. Until a
        # prompt hook publishes the new UUID, the parent's marker is obsolete.
        for session in sessions:
            if (session.get("forkParentSessionId") == sid
                    and _iso_epoch(session.get("startedAt")) > stamp
                    and os.path.realpath(str(session.get("jsonlPath") or "")).startswith(home + os.sep)):
                return None
        started = _codex_process_start_epoch(pane_pid)
        if started and started <= stamp:
            return sid
    except (OSError, ValueError, TypeError):
        pass
    return None


def _codex_pane_hook_epoch(pane_id: str) -> float:
    if not re.fullmatch(r"%[0-9]+", pane_id or ""):
        return 0.0
    try:
        path = Path.home() / ".moss" / "session_hooks" / "codex_panes" / f"{pane_id[1:]}.json"
        return _iso_epoch(json.loads(path.read_text(encoding="utf-8")).get("ts"))
    except (OSError, ValueError, TypeError):
        return 0.0


def _codex_process_start_epoch(pane_pid: int) -> float:
    pid = _codex_process_pid(pane_pid)
    return _process_start_epoch(pid) if pid else 0.0


def _codex_process_pid(pane_pid: int) -> int:
    wrapper_pid = 0
    for pid in _process_tree_pids(pane_pid):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as stream:
                args = [part for part in stream.read().decode("utf-8", "replace").split("\0") if part]
        except OSError:
            continue
        if args and os.path.basename(args[0]) == "codex":
            return pid
        if args and os.path.basename(args[0]) == "node" and any("codex" in part for part in args[1:]):
            wrapper_pid = pid
    return wrapper_pid


def _codex_latest_thread_switch(pane_pid: int, candidate_ids: set[str]) -> tuple[str, float] | None:
    """Read the last fork/resume selected by this Codex TUI process."""
    if not candidate_ids or len(candidate_ids) > 32:
        return None
    pid = _codex_process_pid(pane_pid)
    if not pid:
        return None
    db = os.path.join(_codex_home_of_pane(pane_pid), "logs_2.sqlite")
    if not os.path.isfile(db):
        return None
    ids = sorted(candidate_ids)
    placeholders = ",".join("?" for _ in ids)
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.2) as conn:
            row = conn.execute(
                f"SELECT thread_id, ts, ts_nanos FROM logs WHERE thread_id IN ({placeholders}) "
                "AND process_uuid LIKE ? AND ts >= ? "
                "AND (feedback_log_body LIKE '%rpc.method=\"thread/resume\"%' "
                "OR feedback_log_body LIKE '%rpc.method=\"thread/fork\"%') "
                "ORDER BY id DESC LIMIT 1",
                (*ids, f"pid:{pid}:%", int(_process_start_epoch(pid))),
            ).fetchone()
        if row:
            return str(row[0]), float(row[1]) + float(row[2]) / 1_000_000_000
    except (OSError, sqlite3.Error, TypeError, ValueError):
        pass
    return None


def _iso_epoch(value) -> float:
    from datetime import datetime
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def discover_codex_sessions(force_refresh: bool = False) -> list[dict]:
    """Scan Codex session JSONL files across configured and live Codex homes."""
    now = time.time()
    if (
        not force_refresh
        and hasattr(discover_codex_sessions, '_cache')
        and now - discover_codex_sessions._cache_time < CODEX_DISCOVERY_CACHE_TTL
    ):
        return discover_codex_sessions._cache

    sessions = []
    ignored_subagent_sids: set[str] = set()
    scanned_homes: list[str] = []
    for sessions_dir in _codex_session_dirs():
        codex_home = os.path.dirname(sessions_dir)
        if codex_home not in scanned_homes:
            scanned_homes.append(codex_home)
        history_index = _codex_history_index(codex_home)
        if not os.path.isdir(sessions_dir):
            continue
        for jsonl_path in glob.glob(os.path.join(sessions_dir, "**/*.jsonl"), recursive=True):
            try:
                with open(jsonl_path) as f:
                    first_line = f.readline().strip()
                if not first_line:
                    continue
                meta = json.loads(first_line)
                if meta.get("type") != "session_meta":
                    continue
                payload = meta.get("payload", {})
                sid = payload.get("id", "")
                cwd = payload.get("cwd", "")
                timestamp = payload.get("timestamp", "")
                is_subagent = bool(isinstance(payload.get("source"), dict) and payload["source"].get("subagent"))
                # Collaboration sub-agents share the parent Codex process and
                # may have substantial histories of their own. They are not
                # user-facing MOSS sessions and, if kept here, can steal the
                # parent's tmux mapping because the process has every rollout
                # JSONL open at once.
                if is_subagent:
                    if sid:
                        ignored_subagent_sids.add(sid)
                    continue
                msg_count, last_user_msg, last_ts, last_model = _codex_tail_info(jsonl_path)
                history_entry = history_index.get(sid, {})
                if history_entry:
                    msg_count = max(msg_count, int(history_entry.get("messageCount") or 0))
                    last_user_msg = last_user_msg or history_entry.get("lastUserMessage", "")
                cwd_parts = [p for p in cwd.split("/") if p]
                sessions.append({
                    "sessionId": sid,
                    "cwd": cwd,
                    "cwdShort": cwd_parts[-1] if cwd_parts else cwd,
                    "startedAt": timestamp,
                    # Final liveness is assigned after tmux matching below.
                    # Avoid per-JSONL /proc scans here; on history-heavy hosts
                    # that made cold Codex discovery block the UI for seconds.
                    "alive": False,
                    "kind": "codex",
                    "messageCount": msg_count,
                    "lastActivity": last_ts or timestamp,
                    "lastUserMessage": last_user_msg,
                    "model": last_model,
                    "hasHistory": True,
                    "jsonlPath": jsonl_path,
                    "inTmux": None,
                    "forkParentSessionId": payload.get("forked_from_id"),
                })
            except (OSError, json.JSONDecodeError):
                continue

    # Discover orphan sessions (no JSONL rollout) from history.jsonl.
    known_sids = {s["sessionId"] for s in sessions} | ignored_subagent_sids
    for codex_home in scanned_homes:
        orphans = _discover_orphan_codex_sessions(known_sids, codex_home)
        sessions.extend(orphans)
        known_sids.update(s["sessionId"] for s in orphans)

    sessions = _dedupe_codex_sessions(sessions)
    result = sorted(sessions, key=lambda s: s.get("lastActivity") or s.get("startedAt") or "", reverse=True)

    # Match JSONL sessions to tmux panes using their own runtime identity.
    # Never let callers send to an arbitrary Codex tmux if we cannot establish
    # this mapping; cross-session input is worse than a recoverable "not found".
    live_codex_tmux: set[str] = set()
    unmapped_targets: dict[str, str] = {}  # exact Codex panes awaiting an identifiable thread
    target_metadata: dict[str, dict] = {}
    pane_metadata: dict[int, dict] = {}
    codex_model_by_tmux: dict[str, str] = {}
    try:
        tmux_out = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}\t#{session_created}\t#{session_activity}\t#{E:CC_AGENT_TYPE}\t#{E:MOSS_RESUME_SESSION_ID}\t#{E:CODEX_MODEL}\t#{E:MOSS_FORK_PARENT_SESSION_ID}"],
            capture_output=True, text=True, timeout=5,
        )
        if tmux_out.returncode == 0:
            codex_tmux = []
            resume_marker_tmux = []
            resume_sid_by_tmux: dict[str, str] = {}
            fork_parent_by_tmux: dict[str, str] = {}
            pane_lines_by_tmux: dict[str, list[str]] = {}
            pane_snapshot_ok = False
            try:
                all_panes = subprocess.run(
                    ["tmux", "list-panes", "-a", "-F", "#{session_name}\t#{pane_current_command}\t#{pane_current_path}\t#{pane_tty}\t#{pane_pid}\t#{window_index}\t#{window_id}\t#{pane_id}\t#{pane_index}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                pane_snapshot_ok = all_panes.returncode == 0
                if pane_snapshot_ok:
                    for pane_line in all_panes.stdout.splitlines():
                        pane_parts = pane_line.split("\t", 1)
                        if len(pane_parts) == 2:
                            pane_lines_by_tmux.setdefault(pane_parts[0], []).append(pane_parts[1])
            except Exception:
                pane_snapshot_ok = False
            tty_agent_types = _agent_types_by_tty()
            for line in tmux_out.stdout.strip().split("\n"):
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                tname, created_s = parts[0], parts[1]
                tcreated = int(created_s) if created_s.isdigit() else 0
                activity_s = parts[2] if len(parts) >= 3 else created_s
                tactivity = int(activity_s) if activity_s.isdigit() else tcreated
                pane_cwd = ""
                if len(parts) >= 5:
                    if parts[4].strip():
                        resume_sid_by_tmux[tname] = parts[4].strip()
                    if len(parts) >= 6 and parts[5].strip():
                        codex_model_by_tmux[tname] = parts[5].strip()
                    if len(parts) >= 7 and parts[6].strip():
                        fork_parent_by_tmux[tname] = parts[6].strip()
                else:
                    resume_env = subprocess.run(
                        ["tmux", "show-environment", "-t", tname, "MOSS_RESUME_SESSION_ID"],
                        capture_output=True, text=True, timeout=5,
                    )
                    if resume_env.returncode == 0 and "=" in resume_env.stdout:
                        resume_sid_by_tmux[tname] = resume_env.stdout.strip().split("=", 1)[1]
                pane_lines = pane_lines_by_tmux.get(tname, [])
                pane_returncode = 0 if pane_snapshot_ok else 1
                if not pane_snapshot_ok:
                    pane_out = subprocess.run(
                        ["tmux", "list-panes", "-t", tname, "-F", "#{pane_current_command}\t#{pane_current_path}\t#{pane_tty}\t#{pane_pid}\t#{window_index}\t#{window_id}\t#{pane_id}\t#{pane_index}"],
                        capture_output=True, text=True, timeout=5,
                    )
                    pane_returncode = pane_out.returncode
                    pane_lines = pane_out.stdout.strip().split("\n")
                pane_pid = 0
                codex_panes: list[tuple[str, str, int]] = []  # (window index, cwd, pane pid)
                if pane_returncode == 0:
                    for pane_line in pane_lines:
                        pane_parts = pane_line.split("\t")
                        if len(pane_parts) < 2:
                            continue
                        cmd, path = pane_parts[0], pane_parts[1]
                        tty = pane_parts[2] if len(pane_parts) >= 3 else ""
                        pid_s = pane_parts[3] if len(pane_parts) >= 4 else ""
                        if not pane_cwd:
                            pane_cwd = path
                        detected_type = cmd if cmd in ("claude", "codex") else (
                            tty_agent_types.get(tty.removeprefix("/dev/")) if tty_agent_types is not None
                            else _detect_agent_type_on_tty(tty)
                        )
                        if detected_type == "codex":
                            if pid_s.isdigit():
                                cpid = _codex_agent_pid_from_pane(int(pid_s))
                                pane_metadata[int(pid_s)] = {key: value for key, value in {
                                    "tmuxWindowId": pane_parts[5] if len(pane_parts) > 5 else "",
                                    "tmuxPaneId": pane_parts[6] if len(pane_parts) > 6 else "",
                                    "pid": cpid if cpid > 0 else None,
                                }.items() if value}
                            codex_panes.append((pane_parts[4].strip() if len(pane_parts) >= 5 else "",
                                                path, int(pid_s) if pid_s.isdigit() else 0))
                            if len(codex_panes) == 1:
                                pane_cwd = path
                                if pid_s.isdigit():
                                    pane_pid = int(pid_s)
                marker_sid = resume_sid_by_tmux.get(tname)
                if marker_sid and _validate_session_id(marker_sid) and not codex_panes and len(pane_lines) == 1:
                    resume_marker_tmux.append((tname, tcreated, tactivity, pane_cwd, pane_pid))
                # Session-wide environment markers survive exiting Codex.
                # Only an actual Codex pane establishes a live target.
                if codex_panes:
                    windows_with_codex = {w for w, _c, _p in codex_panes if w}
                    all_windows = {line.split("\t")[4] for line in pane_lines
                                   if len(line.split("\t")) >= 5}
                    if windows_with_codex and len(all_windows) > 1:
                        # Even one Codex window beside Claude/shell needs an
                        # explicit target; the bare name follows the active window.
                        seen_targets: set[str] = set()
                        for win_s, path, pid in codex_panes:
                            target = f"{tname}:{win_s}"
                            if not win_s or target in seen_targets:
                                continue
                            seen_targets.add(target)
                            live_codex_tmux.add(target)
                            codex_tmux.append((target, tcreated, tactivity, path, pid))
                            target_metadata[target] = pane_metadata.get(pid, {})
                    else:
                        live_codex_tmux.add(tname)
                        codex_tmux.append((tname, tcreated, tactivity, pane_cwd, pane_pid))
                        target_metadata[tname] = pane_metadata.get(pane_pid, {})
            empty_targets = {n: c for n, _t, _a, c, _p in codex_tmux
                             if _codex_pane_has_empty_thread(target_metadata.get(n, {}).get("tmuxPaneId") or n)}
            # A blank thread has no durable UUID yet. Expose its exact pane as
            # a pending session rather than binding old resume metadata to it.
            codex_tmux = [pane for pane in codex_tmux if pane[0] not in empty_targets]

            # --- Primary matching: extract session ID from codex process's open FDs ---
            # This is deterministic and immune to CWD/time ambiguity.
            visible_session_ids = {s.get("sessionId") for s in result if s.get("sessionId")}

            def _open_session_ids_from_pid(shell_pid: int) -> set[str]:
                """Find visible rollout JSONLs open in this pane's process subtree."""
                if shell_pid <= 0:
                    return set()
                candidates: set[str] = set()
                try:
                    pids_to_check = _process_tree_pids(shell_pid)
                    for pid in pids_to_check:
                        fd_dir = f"/proc/{pid}/fd"
                        try:
                            for fd_name in os.listdir(fd_dir):
                                try:
                                    target = os.readlink(os.path.join(fd_dir, fd_name))
                                    if target.endswith(".jsonl") and "rollout-" in target:
                                        basename = os.path.basename(target)
                                        parts = basename.replace(".jsonl", "").split("-", 6)
                                        if len(parts) >= 7:
                                            sid = parts[6]
                                            if sid in visible_session_ids:
                                                candidates.add(sid)
                                except OSError:
                                    continue
                        except OSError:
                            continue
                except (ValueError, OSError):
                    pass
                return candidates

            # A user may exit Codex and start a new agent in the same tmux pane.
            # In that case MOSS_RESUME_SESSION_ID is stale, while the active
            # process's rollout FD can identify the current thread only when
            # unambiguous. The original resume argv survives /new and /clear.
            for tname, _tcreated, _tactivity, _pane_cwd_t, ppid in codex_tmux[:]:
                # A unique footer title names the displayed thread even when
                # an older rollout is still open after /new. Otherwise use
                # an unambiguous rollout FD. Otherwise keep a pane placeholder.
                pane_id = target_metadata.get(tname, {}).get("tmuxPaneId") or ""
                footer_sid = _codex_id_from_footer(pane_id or tname, ppid) if ppid > 0 else None
                hook_sid = _codex_id_from_pane_hook(pane_id, ppid, result)
                open_ids = _open_session_ids_from_pid(ppid)
                candidates = open_ids | ({hook_sid} if hook_sid else set())
                # /fork can allocate its child rollout before a prompt hook
                # runs, while /resume does not fire SessionStart at all.
                process_started = _codex_process_start_epoch(ppid)
                if open_ids and process_started:
                    candidates.update(
                        s["sessionId"] for s in result
                        if s.get("sessionId") and s.get("forkParentSessionId") in open_ids
                        and _iso_epoch(s.get("startedAt")) >= process_started
                    )
                switched = (_codex_latest_thread_switch(ppid, candidates)
                            if hook_sid or len(candidates) > 1 else None)
                if switched and switched[1] > (_codex_pane_hook_epoch(pane_id) if hook_sid else 0):
                    process_sid = switched[0]
                else:
                    # A single open rollout contradicting an older hook is
                    # stronger than that hook once the process has switched.
                    fd_sid = next(iter(open_ids)) if len(open_ids) == 1 else None
                    visible_sid = (_codex_id_from_visible_history(pane_id or tname, ppid, result)
                                   if not footer_sid and not hook_sid and not fd_sid else None)
                    process_sid = footer_sid or (fd_sid if fd_sid and fd_sid != hook_sid else hook_sid or fd_sid or visible_sid)
                # The resume marker is per tmux session; with several Codex
                # windows it cannot say which window it belongs to.
                marker_sid = resume_sid_by_tmux.get(tname) if ":" not in tname else None
                # A session-wide resume marker is only a launch hint. /new can
                # replace that thread while the Codex process stays alive.
                sid = process_sid
                if sid not in visible_session_ids:
                    continue
                matched_session = next((s for s in result if s.get("sessionId") == sid), None)
                if matched_session and not matched_session.get("inTmux"):
                    matched_session["inTmux"] = tname
                    # Codex's rollout forked_from_id refers to its private
                    # snapshot identity. MOSS's tmux marker preserves the
                    # user-visible source session selected for the fork.
                    if fork_parent_by_tmux.get(tname):
                        matched_session["forkParentSessionId"] = fork_parent_by_tmux[tname]
                    if process_sid and process_sid != marker_sid and ":" not in tname:
                        try:
                            subprocess.run(
                                ["tmux", "set-environment", "-t", tname, "MOSS_RESUME_SESSION_ID", sid],
                                capture_output=True,
                                text=True,
                                timeout=5,
                            )
                        except (FileNotFoundError, subprocess.TimeoutExpired):
                            pass
                    codex_tmux = [(n, t, a, c, p) for n, t, a, c, p in codex_tmux if n != tname]

            # If Codex exited back to the shell, the pane has no live Codex
            # process but the tmux-scoped resume marker is still enough to show
            # the original UUID as recoverable from that tmux instead of a
            # detached history-only row with no visible terminal.
            for tname, _tcreated, _tactivity, _pane_cwd_t, _ppid in resume_marker_tmux:
                if tname in empty_targets:
                    continue
                if any(s.get("inTmux") == tname for s in result):
                    continue
                sid = resume_sid_by_tmux.get(tname)
                if sid not in visible_session_ids:
                    continue
                matched_session = next((s for s in result if s.get("sessionId") == sid), None)
                if matched_session and not matched_session.get("inTmux"):
                    matched_session["inTmux"] = tname
            # Cwd, window/process birth times, activity and prompt text cannot
            # identify a thread. In particular, A's first post-/clear rollout
            # can be newer than B's process in the same cwd. Do not assign it
            # to B: keep an exact pane placeholder until direct identity returns.
            unmapped_targets = {n: c for n, _t, _a, c, _p in codex_tmux}
            unmapped_targets.update(empty_targets)
    except Exception:
        pass

    # Model authority: Codex's live TUI footer is the current model, then the
    # tmux CODEX_MODEL env, then the owner-isolated state DB, then the JSONL
    # tail. Long-lived panes can keep stale CODEX_MODEL after /model switches.
    try:
        db_models = _codex_thread_models()
    except Exception:
        db_models = {}
    for s in result:
        if s.get("inTmux"):
            s.update(target_metadata.get(s["inTmux"], {}))
            live_model = _codex_model_from_tmux_footer(s.get("tmuxPaneId") or s["inTmux"]) or codex_model_by_tmux.get(s["inTmux"])
            if live_model:
                s["model"] = live_model
        elif not s.get("model"):
            fallback_model = db_models.get(str(s.get("sessionId") or ""))
            if fallback_model:
                s["model"] = fallback_model

    # Empty, stale JSONL files are usually aborted/picker sessions. They create
    # confusing blank cards and can steal a tmux mapping from a real resumed
    # session, so only keep empty sessions while their JSONL is still fresh.
    def _recent_codex_activity(s: dict) -> bool:
        from datetime import datetime
        ts = s.get("lastActivity") or s.get("startedAt")
        if not ts:
            return False
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            return (time.time() - dt.timestamp()) < 24 * 3600
        except (TypeError, ValueError):
            return False

    result = [s for s in result if s.get("messageCount", 0) > 0 or s.get("alive") or s.get("inTmux") or _recent_codex_activity(s)]

    # Deduplicate multiple JSONLs for the same logical Codex thread. Prefer the
    # mapped/live entry, then the newest activity, then the longer history.
    def _codex_sort_key(s: dict) -> tuple:
        return (
            bool(s.get("inTmux")),
            bool(s.get("alive")),
            str(s.get("lastActivity") or s.get("startedAt") or ""),
            int(s.get("messageCount") or 0),
        )

    by_sid: dict[str, dict] = {}
    for s in result:
        sid = s.get("sessionId")
        if not sid:
            continue
        if sid not in by_sid or _codex_sort_key(s) > _codex_sort_key(by_sid[sid]):
            by_sid[sid] = s
    result = sorted(by_sid.values(), key=lambda s: s.get("lastActivity") or s.get("startedAt") or "", reverse=True)

    # After tmux matching, liveness for the board should mean "has a live pane",
    # not merely "JSONL was touched recently" or "same cwd has a Codex process".
    for s in result:
        s["alive"] = bool(s.get("inTmux") and s.get("inTmux") in live_codex_tmux)
        if not s["alive"]:
            s["status"] = "history_only"
        # Live panes only: the first status read scans a rollout once, and
        # history-only rollouts can add up to hundreds of MB.
        status_line = codex_status(s.get("jsonlPath")) if s["alive"] else None
        if status_line:
            s["statusLine"] = status_line

    discover_codex_sessions._unmapped_targets = unmapped_targets
    discover_codex_sessions._target_metadata = target_metadata
    discover_codex_sessions._scanned_homes = scanned_homes
    discover_codex_sessions._cache = result
    discover_codex_sessions._cache_by_id = {s.get("sessionId"): s for s in result if s.get("sessionId")}
    discover_codex_sessions._cache_time = time.time()
    return result


def get_codex_session_metadata(session_id: str, force_refresh: bool = False) -> dict | None:
    """Return Codex session metadata, using the discovery index when possible."""
    if not _validate_session_id(session_id):
        return None
    cached = getattr(discover_codex_sessions, "_cache_by_id", {})
    target = cached.get(session_id)
    if not force_refresh and target and os.path.isfile(target.get("jsonlPath", "")):
        return target
    sessions = discover_codex_sessions(force_refresh=force_refresh)
    target = next((s for s in sessions if s.get("sessionId") == session_id), None)
    if target or force_refresh:
        return target
    sessions = discover_codex_sessions(force_refresh=True)
    return next((s for s in sessions if s.get("sessionId") == session_id), None)


def find_codex_tmux_for_session(session_id: str) -> str | None:
    """Return the tmux session for a Codex session only when precisely mapped."""
    if not _validate_session_id(session_id):
        return None
    target = get_codex_session_metadata(session_id, force_refresh=True)
    return target.get("inTmux") if target else None


def get_codex_jsonl_path(session_id: str) -> str | None:
    """Find JSONL path for a Codex session by its ID."""
    target = get_codex_session_metadata(session_id)
    return target["jsonlPath"] if target else None
