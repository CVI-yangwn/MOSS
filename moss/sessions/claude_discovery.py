"""Discovering Claude Code sessions and locating their process and pane."""

import glob
import json
import os
import signal
import subprocess
import time

from ..session_status import claude_last_user_message, claude_status
from ..paths import PROJECTS_DIR, get_claude_config_dirs, get_projects_dirs, get_session_dirs
from .ids import _safe_parse_session_json, _validate_session_id, cwd_to_slug
from .processes import (
    _claude_pid_has_session_jsonl,
    _collect_tmux_info,
    _find_claude_pids_on_ttys,
    _find_tmux_pane,
    _pid_has_real_tty,
    _process_env_value,
    _process_start_time,
    is_pid_alive,
)
from .claude_history import _is_hidden_claude_user_entry


def _discover_from_running_processes(candidates_by_sid: dict[str, list[dict]]):
    """Discover sessions from running claude processes by matching to JSONL files.

    For Claude >= 2.1 where sessions/*.json is no longer written, we scan /proc
    for claude processes, get their CWD, convert to project slug, and find the
    most recently modified JSONL in that project directory.
    """
    # Find running claude processes and their CWDs
    claude_procs: list[tuple[int, str]] = []  # (pid, cwd)
    try:
        for pid_entry in os.listdir("/proc"):
            if not pid_entry.isdigit():
                continue
            pid = int(pid_entry)
            try:
                cmdline_path = f"/proc/{pid}/cmdline"
                with open(cmdline_path, "rb") as f:
                    cmdline = f.read().decode("utf-8", errors="replace")
                # Match only top-level claude processes (not node/python subprocesses)
                args = cmdline.split("\0")
                if not args:
                    continue
                # The binary should end with 'claude' or be 'claude'
                bin_name = os.path.basename(args[0])
                if bin_name != "claude":
                    continue
                proc_cwd = os.readlink(f"/proc/{pid}/cwd")
                claude_procs.append((pid, proc_cwd))
            except (OSError, PermissionError):
                continue
    except OSError:
        return

    if not claude_procs:
        return

    # For each process, find matching JSONL in projects dir
    for pid, cwd in claude_procs:
        proc_started = _process_start_time(pid)
        slug = cwd_to_slug(cwd)
        # Search all project dirs for this slug
        for pdir in get_projects_dirs():
            proj_dir = os.path.join(pdir, slug)
            if not os.path.isdir(proj_dir):
                continue
            # Find the most recently modified .jsonl (top-level only, skip subagents)
            best_jsonl = None
            best_mtime = 0
            try:
                for fname in os.listdir(proj_dir):
                    if not fname.endswith(".jsonl"):
                        continue
                    fpath = os.path.join(proj_dir, fname)
                    if not os.path.isfile(fpath):
                        continue
                    mtime = os.path.getmtime(fpath)
                    if mtime > best_mtime:
                        best_mtime = mtime
                        best_jsonl = fname
            except OSError:
                continue

            if best_jsonl:
                # Do not bind a newly launched Claude process to an older
                # history file from the same cwd. Until Claude writes a fresh
                # JSONL/metadata entry, MOSS should treat that pane as tmux-only.
                if proc_started and best_mtime + 1 < proc_started:
                    continue
                sid = best_jsonl[:-6]  # strip .jsonl
                if not _validate_session_id(sid):
                    continue
                if sid in candidates_by_sid:
                    # Update PID if this process is alive and existing entry is dead
                    for existing in candidates_by_sid[sid]:
                        if not is_pid_alive(existing.get("pid", 0)):
                            existing["pid"] = pid
                    continue
                candidates_by_sid.setdefault(sid, []).append({
                    "sessionId": sid,
                    "pid": pid,
                    "cwd": cwd,
                    "startedAt": int(best_mtime * 1000) - 86400000,  # approximate
                    "kind": "process",
                })
                break  # found match for this process


def _activity_sort_value(session: dict) -> tuple[int, str]:
    last = session.get("lastActivity")
    if isinstance(last, str) and last:
        return (1, last)
    started = session.get("startedAt") or 0
    try:
        started_int = int(started)
    except (TypeError, ValueError):
        started_int = 0
    return (0, f"{started_int:020d}")


def _dedupe_alive_tmux_sessions(sessions: list[dict]) -> list[dict]:
    """Only one live Claude session can own a tmux pane at a time."""
    best_by_pane: dict[str, dict] = {}
    duplicates: set[str] = set()
    for session in sessions:
        pane = session.get("inTmux")
        if not session.get("alive") or not pane:
            continue
        current = best_by_pane.get(pane)
        if current is None or _activity_sort_value(session) > _activity_sort_value(current):
            if current is not None:
                duplicates.add(current.get("sessionId", ""))
            best_by_pane[pane] = session
        else:
            duplicates.add(session.get("sessionId", ""))
    if not duplicates:
        return sessions
    return [session for session in sessions if session.get("sessionId") not in duplicates]


def _resolve_continued_claude_session(session_id: str, cwd: str) -> str:
    """Follow Claude 2.1 ``continued-in`` rollover markers for a live pane.

    Claude's background-daemon handoff can keep the same TUI process and pane
    while moving future transcript writes to a new UUID. SessionStart does not
    fire for this internal rollover, so the pane hook still names the frozen
    predecessor. Only accept a marker when the successor JSONL exists in the
    same cwd project directory.
    """
    current = session_id
    slug = cwd_to_slug(cwd)
    for _ in range(4):
        successor = ""
        for projects_dir in get_projects_dirs():
            path = os.path.join(projects_dir, slug, f"{current}.jsonl")
            if not os.path.isfile(path):
                continue
            try:
                size = os.path.getsize(path)
                with open(path, "rb") as fh:
                    fh.seek(max(0, size - 65536))
                    if size > 65536:
                        fh.readline()
                    lines = fh.read().decode("utf-8", errors="replace").splitlines()
                for line in reversed(lines):
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if entry.get("type") == "continued-in":
                        candidate = str(entry.get("continuedInSessionId") or "")
                        if _validate_session_id(candidate):
                            candidate_path = os.path.join(projects_dir, slug, f"{candidate}.jsonl")
                            if os.path.isfile(candidate_path):
                                successor = candidate
                        break
            except OSError:
                continue
            if successor:
                break
        if not successor or successor == current:
            break
        current = successor
    return current


def _read_authoritative_pane_sessions(tmux_ttys: set[str]) -> list[dict]:
    """Authoritative pane->session bindings published by the SessionStart hook.

    Multiple Claude sessions can share one cwd, so /proc + newest-jsonl heuristics
    cannot tell which tmux pane runs which session UUID. The SessionStart hook
    (scripts/hooks/moss_session_start.sh) records each pane's real current UUID —
    keyed by tmux's own ``$TMUX_PANE`` — into ~/.moss/session_hooks/panes/.
    It re-fires on new/resume/fork/clear, so the mapping stays current.

    Returns a list of live entries: {sid, pane_target, tty, pid, cwd}. Stale
    files (pane no longer exists, or no longer runs claude) are ignored, never
    deleted — this reader stays read-only.
    """
    panes_dir = os.path.join(os.path.expanduser("~"), ".moss", "session_hooks", "panes")
    try:
        fnames = os.listdir(panes_dir)
    except OSError:
        return []
    if not fnames:
        return []

    # Live pane_id -> (tty, pane_target). One tmux call.
    live: dict[str, tuple[str, str]] = {}
    try:
        result = subprocess.run(
            ["tmux", "list-panes", "-a", "-F",
             "#{pane_id}\t#{pane_tty}\t#{session_name}:#{window_index}.#{pane_index}"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n"):
                parts = line.split("\t")
                if len(parts) == 3:
                    live[parts[0]] = (parts[1], parts[2])
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []
    if not live:
        return []

    claude_by_tty: dict[str, int] = {}
    for cpid, ps_tty in _find_claude_pids_on_ttys(tmux_ttys):
        claude_by_tty.setdefault(ps_tty, cpid)

    entries: list[dict] = []
    for fname in fnames:
        if not fname.endswith(".json"):
            continue
        try:
            with open(os.path.join(panes_dir, fname)) as f:
                rec = json.load(f)
        except (OSError, json.JSONDecodeError):
            continue
        pane_id = rec.get("pane_id") or ""
        sid = rec.get("session_id") or ""
        if not _validate_session_id(sid) or pane_id not in live:
            continue
        sid = _resolve_continued_claude_session(sid, rec.get("cwd") or "")
        tty, pane_target = live[pane_id]
        pid = claude_by_tty.get(tty)
        if not pid:
            continue  # pane exists but no longer runs claude
        entries.append({
            "sid": sid,
            "pane_target": pane_target,
            "tty": tty,
            "pid": pid,
            "cwd": rec.get("cwd") or "",
        })
    return entries


_CONTINUED_IN_TAIL_BYTES = 16384
_CONTINUATION_MAX_HOPS = 8


def _find_claude_jsonl(sid: str, cwd: str) -> str | None:
    slug = cwd_to_slug(cwd)
    for pdir in get_projects_dirs():
        candidate = os.path.join(pdir, slug, f"{sid}.jsonl")
        if os.path.isfile(candidate):
            return candidate
    return None


def _continued_in_target(jsonl_path: str) -> str | None:
    """Session id this transcript was continued in, if it ends with that marker.

    Claude Code can move a live conversation into a new transcript file and
    leaves a ``continued-in`` record at the end of the old one. Only a trailing
    marker counts: a user/assistant record after it means the old session was
    resumed and is live again.
    """
    try:
        size = os.path.getsize(jsonl_path)
        with open(jsonl_path, "rb") as f:
            if size > _CONTINUED_IN_TAIL_BYTES:
                f.seek(size - _CONTINUED_IN_TAIL_BYTES)
                f.readline()
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = obj.get("type")
        if kind == "continued-in":
            target = obj.get("continuedInSessionId")
            return target if isinstance(target, str) and _validate_session_id(target) else None
        if kind in ("user", "assistant"):
            return None
    return None


def _follow_continuation(sid: str, cwd: str) -> str:
    """Follow ``continued-in`` markers from ``sid`` to the transcript still being written."""
    current, seen = sid, {sid}
    for _ in range(_CONTINUATION_MAX_HOPS):
        path = _find_claude_jsonl(current, cwd)
        target = _continued_in_target(path) if path else None
        if not target or target in seen or not _find_claude_jsonl(target, cwd):
            break
        seen.add(target)
        current = target
    return current


def discover_sessions() -> list[dict]:
    """Discover all Claude Code sessions, deduplicated by sessionId.

    Uses smart scoring to prefer alive+tmux PIDs when multiple entries exist
    for the same sessionId. Results cached for 2 seconds.
    """
    now = time.time()
    if hasattr(discover_sessions, '_cache') and now - discover_sessions._cache_time < 2:
        return discover_sessions._cache

    # Collect tmux info ONCE (avoids N subprocess calls)
    tmux_ttys, tty_to_pane, cwd_to_claude_pid = _collect_tmux_info()

    # Collect ALL candidates per sessionId
    candidates_by_sid: dict[str, list[dict]] = {}

    # Source 1: Legacy sessions/*.json files (Claude < 2.1)
    for sessions_dir in get_session_dirs():
        for fpath in glob.glob(os.path.join(sessions_dir, "*.json")):
            try:
                with open(fpath) as f:
                    content = f.read()
            except OSError:
                continue

            data = _safe_parse_session_json(content)
            if not data or "sessionId" not in data:
                continue

            sid = data["sessionId"]
            if not _validate_session_id(sid):
                continue
            candidates_by_sid.setdefault(sid, []).append(data)

    # Source 2: Daemon roster (Claude >= 2.1)
    for claude_dir in get_claude_config_dirs():
        roster_path = os.path.join(claude_dir, "daemon", "roster.json")
        try:
            with open(roster_path) as f:
                roster = json.load(f)
            for _short, worker in roster.get("workers", {}).items():
                sid = worker.get("sessionId")
                if not _validate_session_id(sid):
                    continue
                if sid in candidates_by_sid:
                    continue
                candidates_by_sid.setdefault(sid, []).append({
                    "sessionId": sid,
                    "pid": worker.get("pid", 0),
                    "cwd": worker.get("cwd", os.path.expanduser("~")),
                    "startedAt": worker.get("startedAt") or 0,
                    "kind": "daemon",
                })
        except (OSError, json.JSONDecodeError):
            pass

    # Source 3: Running claude processes matched to JSONL project files
    _discover_from_running_processes(candidates_by_sid)

    # Source 4: authoritative pane->session map from the SessionStart hook.
    # Guarantees every live pane's true UUID gets a candidate (the newest-jsonl
    # heuristic can miss siblings under a shared cwd) and lets pane assignment
    # bind each session to its own pane instead of a collapsed guess.
    pane_target_by_sid: dict[str, str] = {}
    sid_by_pane_target: dict[str, str] = {}
    pid_by_pane_target: dict[str, int] = {}
    for _entry in _read_authoritative_pane_sessions(tmux_ttys):
        pane_target_by_sid.setdefault(_entry["sid"], _entry["pane_target"])
        sid_by_pane_target.setdefault(_entry["pane_target"], _entry["sid"])
        pid_by_pane_target.setdefault(_entry["pane_target"], _entry["pid"])
        if _entry["sid"] not in candidates_by_sid:
            candidates_by_sid.setdefault(_entry["sid"], []).append({
                "sessionId": _entry["sid"],
                "pid": _entry["pid"],
                "cwd": _entry["cwd"] or os.path.expanduser("~"),
                "startedAt": _process_start_time(_entry["pid"]) or 0,
                "kind": "hook",
            })

    # Source 5: conversations Claude Code continued in a new transcript. The
    # registry/hook entry of the live process still names the old id, whose file
    # stopped growing, so re-point those candidates at the newest transcript.
    for old_sid in list(candidates_by_sid):
        old_cwd = next((c.get("cwd") for c in candidates_by_sid[old_sid] if c.get("cwd")), os.path.expanduser("~"))
        new_sid = _follow_continuation(old_sid, old_cwd)
        if new_sid == old_sid:
            continue
        moved = [dict(c, continuedFrom=old_sid) for c in candidates_by_sid.pop(old_sid)]
        candidates_by_sid.setdefault(new_sid, []).extend(moved)
        if old_sid in pane_target_by_sid:
            pane_target_by_sid.setdefault(new_sid, pane_target_by_sid.pop(old_sid))
        for pane, bound in sid_by_pane_target.items():
            if bound == old_sid:
                sid_by_pane_target[pane] = new_sid

    def _score_candidate(d: dict) -> tuple:
        """Score a candidate: alive+tmux > alive+tty > alive > dead, then continuation, then startedAt."""
        pid = d.get("pid", 0)
        alive = is_pid_alive(pid)
        has_tty = False
        in_tmux = False
        if alive:
            try:
                tty = os.readlink(f"/proc/{pid}/fd/0")
                has_tty = tty.startswith("/dev/pts/") or tty.startswith("/dev/tty")
                if has_tty:
                    in_tmux = tty in tmux_ttys
            except OSError:
                pass
        return (alive and in_tmux, alive and has_tty, alive, bool(d.get("continuedFrom")), d.get("startedAt") or 0)

    # Pick best candidate per sessionId
    by_session_id: dict[str, dict] = {}
    for sid, candidates in candidates_by_sid.items():
        by_session_id[sid] = max(candidates, key=_score_candidate)

    sessions = []
    for sid, data in by_session_id.items():
        alive = is_pid_alive(data["pid"])
        cwd = data.get("cwd", os.path.expanduser("~"))
        slug = cwd_to_slug(cwd)
        # Search for JSONL in all project dirs
        jsonl_path = None
        for pdir in get_projects_dirs():
            candidate = os.path.join(pdir, slug, f"{sid}.jsonl")
            if os.path.exists(candidate):
                jsonl_path = candidate
                break
        if jsonl_path is None:
            jsonl_path = os.path.join(PROJECTS_DIR, slug, f"{sid}.jsonl")

        msg_count = 0
        last_timestamp = None
        last_user_msg = None
        last_model = None

        if os.path.exists(jsonl_path):
            try:
                fsize = os.path.getsize(jsonl_path)
                # Fast path: read only tail of file for last_timestamp and last_user_msg
                # Approximate msg_count from file size (avg ~2KB per message)
                msg_count = max(1, fsize // 2048)
                tail_bytes = min(fsize, 32768)  # Read last 32KB
                with open(jsonl_path, 'rb') as f:
                    if fsize > tail_bytes:
                        f.seek(fsize - tail_bytes)
                        f.readline()  # discard partial first line
                    tail_lines = f.read().decode('utf-8', errors='replace').splitlines()
                for line in reversed(tail_lines):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not last_timestamp:
                        ts = obj.get("timestamp")
                        if ts:
                            last_timestamp = ts
                    if not last_user_msg and obj.get("type") == "user":
                        content = obj.get("message", {}).get("content")
                        if isinstance(content, str) and not _is_hidden_claude_user_entry(obj, content):
                            cleaned = content.strip()
                            if cleaned and not cleaned.startswith(("<local-command-", "<command-name>", "<task-notification>", "<system-reminder>")):
                                last_user_msg = cleaned[:200]
                        elif isinstance(content, list) and not _is_hidden_claude_user_entry(obj, content):
                            texts = [
                                str(b.get("text") or "").strip()
                                for b in content
                                if isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").strip()
                            ]
                            joined = " ".join(texts).strip()
                            if joined and not joined.startswith(("<local-command-", "<command-name>", "<task-notification>", "<system-reminder>")):
                                last_user_msg = joined[:200]
                    if not last_model and obj.get("type") == "assistant":
                        model = obj.get("message", {}).get("model")
                        if model:
                            last_model = str(model)
                    if last_timestamp and last_user_msg and last_model:
                        break
            except OSError:
                pass

        # A long tool result can push every assistant record outside the 32KB
        # JSONL tail window above. Do not report no/stale model in that interval:
        # the live Claude process has the exact model selected at launch (and by
        # current Claude Code model switching). This also avoids the frontend
        # falling back to an old owner setting, e.g. showing Opus 4.8 for an
        # Opus 5.5 process while its tail contains only tool output.
        if not last_model and alive:
            last_model = _process_env_value(int(data.get("pid") or 0), "ANTHROPIC_MODEL") or None

        cwd_parts = [p for p in cwd.split("/") if p]
        cwd_short = cwd_parts[-1] if cwd_parts else cwd

        # Check if session is running in a tmux pane.
        # Prefer the authoritative pane->session binding published by the
        # SessionStart hook; it is exact even when several sessions share a cwd.
        tmux_pane = pane_target_by_sid.get(sid)

        def _claim_ok(cand: str) -> bool:
            # Never let a heuristic assign a pane that authoritatively belongs to
            # a different session (prevents shared-cwd pane theft).
            return bool(cand) and sid_by_pane_target.get(cand, sid) == sid

        if not tmux_pane and alive:
            pid = data["pid"]
            try:
                tty = os.readlink(f"/proc/{pid}/fd/0")
                if tty.startswith("/dev/"):
                    cand = tty_to_pane.get(tty)
                    # fd/0 -> pts -> pane is ground truth for occupancy. Normally
                    # defer to the hook binding (_claim_ok) to avoid shared-cwd
                    # pane theft. But when the pane's hook sid is stale — Claude
                    # rotated its session id mid-session without re-firing
                    # SessionStart and left no followable continued-in marker —
                    # self-heal: claim the pane iff this pid IS the pane's live
                    # process AND this session's own rollout is the file that pid
                    # has open. The jsonl-open check distinguishes the live
                    # successor from the phantom predecessor, which borrowed the
                    # same live pid but no longer owns the rollout.
                    if cand and (
                        _claim_ok(cand)
                        or (pid_by_pane_target.get(cand) == pid
                            and _claude_pid_has_session_jsonl(pid, sid))
                    ):
                        tmux_pane = cand
                        _stale_sid = sid_by_pane_target.get(cand)
                        if _stale_sid and _stale_sid != sid:
                            pane_target_by_sid.pop(_stale_sid, None)
                        sid_by_pane_target[cand] = sid
            except OSError:
                pass

            # If selected PID isn't on a tmux TTY (e.g. bridge process with /dev/null),
            # scan for a claude process on tmux TTYs with matching CWD
            if not tmux_pane:
                claude_pid = cwd_to_claude_pid.get(cwd)
                if claude_pid:
                    try:
                        tty = os.readlink(f"/proc/{claude_pid}/fd/0")
                        cand = tty_to_pane.get(tty)
                        if _claim_ok(cand):
                            tmux_pane = cand
                    except OSError:
                        pass

        session_item = {
            "sessionId": sid,
            "pid": data["pid"],
            "cwd": cwd,
            "cwdShort": cwd_short,
            "startedAt": data.get("startedAt"),
            "alive": alive,
            "kind": data.get("kind", "unknown"),
            "messageCount": msg_count,
            "lastActivity": last_timestamp,
            "lastUserMessage": last_user_msg,
            "model": last_model,
            "hasHistory": os.path.exists(jsonl_path),
            "inTmux": tmux_pane,
        }
        if data.get("continuedFrom"):
            session_item["continuedFrom"] = data["continuedFrom"]
        status_line = claude_status(jsonl_path, int(data.get("pid") or 0) if alive else 0)
        if not last_user_msg and os.path.exists(jsonl_path):
            last_user_msg = claude_last_user_message(jsonl_path)
            if last_user_msg:
                session_item["lastUserMessage"] = last_user_msg
        if status_line:
            session_item["statusLine"] = status_line
            if status_line.get("model"):
                session_item["model"] = status_line["model"]
        if tmux_pane:
            tmux_name = str(tmux_pane).split(":", 1)[0]
            try:
                fork_env = subprocess.run(
                    ["tmux", "show-environment", "-t", tmux_name, "MOSS_FORK_PARENT_SESSION_ID"],
                    capture_output=True, text=True, timeout=3,
                )
                if fork_env.returncode == 0 and "=" in fork_env.stdout:
                    session_item["forkParentSessionId"] = fork_env.stdout.strip().split("=", 1)[1]
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass
        sessions.append(session_item)

    sessions = _dedupe_alive_tmux_sessions(sessions)
    result = sorted(sessions, key=lambda s: s.get("startedAt") or 0, reverse=True)
    discover_sessions._cache = result
    discover_sessions._cache_time = now
    return result


def kill_session(session_id: str) -> dict:
    """Kill a session's process by sessionId. Returns status dict."""
    meta = get_session_metadata(session_id)
    if not meta:
        return {"success": False, "error": "Session not found"}

    pid = meta.get("pid")
    if not pid:
        return {"success": False, "error": "No PID in session metadata"}

    if not is_pid_alive(pid):
        return {"success": True, "message": "Process already dead", "pid": pid}

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return {"success": True, "message": "Process already dead", "pid": pid}
    except PermissionError:
        return {"success": False, "error": f"Permission denied killing PID {pid}"}

    return {"success": True, "message": f"Sent SIGTERM to PID {pid}", "pid": pid}


def _session_registry_entries(session_id: str) -> tuple[list[dict], dict[int, str]]:
    """Process registry entries (``sessions/*.json``) split into this session's and the rest.

    An entry belongs to the session when it names it, when it is the foreground
    client of a background job of it (``parkedJobId`` is the first 8 characters of
    the session id), or when its recorded session continued into it (``continued-in``).
    The second value maps pid -> session id for every other entry.
    """
    members: list[dict] = []
    others: dict[int, str] = {}
    for sessions_dir in get_session_dirs():
        for fpath in glob.glob(os.path.join(sessions_dir, "*.json")):
            try:
                with open(fpath) as f:
                    data = _safe_parse_session_json(f.read())
            except OSError:
                continue
            if not data or "sessionId" not in data:
                continue
            sid = str(data["sessionId"])
            mine = sid == session_id or data.get("parkedJobId") == session_id[:8]
            if not mine and _validate_session_id(sid):
                mine = _follow_continuation(sid, str(data.get("cwd") or os.path.expanduser("~"))) == session_id
            if mine:
                members.append(data)
            elif data.get("pid"):
                others[int(data["pid"])] = sid
    return members, others


def _find_session_tmux_pane(session_id: str) -> tuple[str | None, int | None]:
    """Find tmux pane for a session. Returns (pane_target, pid) or (None, None).

    Input must never reach another session, so a pane is returned only when it is
    certain:
    1. a process of this session (see ``_session_registry_entries``) has a real
       terminal in tmux, or
    2. exactly one Claude pane could be running it: panes whose process belongs to
       another registered session are excluded, and the rest must share this
       session's cwd (when known) or have it as their newest transcript.
    Several remaining candidates (typical when panes share a cwd and the session
    runs in a terminal-less background job) is ambiguous: answer "not found"
    instead of guessing.
    """
    members, other_pid_sid = _session_registry_entries(session_id)
    our_cwd = next((str(d["cwd"]) for d in members if d.get("cwd")), "")
    our_pids = [int(d["pid"]) for d in members if d.get("pid") and is_pid_alive(int(d["pid"]))]

    tmux_ttys, tty_to_pane, _ = _collect_tmux_info()

    for pid in our_pids:
        tty = _pid_has_real_tty(pid)
        if tty and tty in tty_to_pane:
            return tty_to_pane[tty], pid

    candidates: dict[str, int] = {}
    for cpid, ps_tty in _find_claude_pids_on_ttys(tmux_ttys):
        if other_pid_sid.get(cpid) not in (None, session_id):
            continue  # this pane runs another registered session
        pane = tty_to_pane.get(ps_tty)
        if not pane:
            continue
        try:
            proc_cwd = os.readlink(f"/proc/{cpid}/cwd")
        except OSError:
            continue
        if our_cwd:
            if proc_cwd != our_cwd:
                continue
        elif _newest_transcript_id(proc_cwd) != session_id:
            # Claude >= 2.1 may not write sessions/*.json: fall back to the pane's
            # newest transcript, which is only meaningful if it is this session's.
            continue
        candidates.setdefault(pane, cpid)
    if len(candidates) == 1:
        pane, cpid = next(iter(candidates.items()))
        return pane, cpid
    return None, None


def _newest_transcript_id(cwd: str) -> str | None:
    """Session id of the most recently modified transcript in a cwd's project dirs."""
    slug = cwd_to_slug(cwd)
    newest_sid, newest_mtime = None, 0.0
    for pdir in get_projects_dirs():
        proj_dir = os.path.join(pdir, slug)
        try:
            names = os.listdir(proj_dir)
        except OSError:
            continue
        for fname in names:
            if not fname.endswith(".jsonl"):
                continue
            try:
                mtime = os.path.getmtime(os.path.join(proj_dir, fname))
            except OSError:
                continue
            if mtime > newest_mtime:
                newest_sid, newest_mtime = fname[:-6], mtime
    return newest_sid


def get_session_metadata(session_id: str) -> dict | None:
    """Get session metadata by sessionId.

    Prefers the alive process with a real terminal (for TIOCSTI injection).
    Falls back to the most recently started entry.
    """
    candidates, _ = _session_registry_entries(session_id)
    if not candidates:
        return None

    def _score(d):
        pid = d.get("pid", 0)
        alive = is_pid_alive(pid)
        has_tty = False
        in_tmux = False
        if alive:
            tty = _pid_has_real_tty(pid)
            has_tty = tty is not None
            if has_tty:
                in_tmux = _find_tmux_pane(tty) is not None
        # Prefer: alive+tmux > alive+tty > alive > dead, then by startedAt
        return (alive and in_tmux, alive and has_tty, alive, d.get("startedAt") or 0)

    return max(candidates, key=_score)
