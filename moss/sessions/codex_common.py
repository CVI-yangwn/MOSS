"""Codex homes, state databases and footer model detection."""

import glob
import os
import re
import subprocess
import time


_CODEX_MODEL_STATUS_RE = re.compile(
    r"^\s*((?:gpt|o\d|claude|gemini|deepseek)[A-Za-z0-9._-]*)\s+(?:low|medium|high|xhigh)\s+·\s+",
    re.IGNORECASE | re.MULTILINE,
)


def _codex_home_for_session_path(jsonl_path: str) -> str | None:
    parts = os.path.abspath(jsonl_path).split(os.sep)
    try:
        sessions_index = len(parts) - 1 - parts[::-1].index("sessions")
    except ValueError:
        return None
    home_parts = parts[:sessions_index]
    if not home_parts:
        return os.sep
    return os.sep.join(home_parts) or os.sep


_CODEX_DB = os.path.expanduser("~/.codex/state_5.sqlite")  # legacy default; discovery scans every candidate home


def _codex_state_dbs() -> list[str]:
    """state_*.sqlite files across every candidate Codex home, live homes first."""
    dbs: list[str] = []
    for home in _candidate_codex_homes():
        for db in sorted(glob.glob(os.path.join(home, "state_*.sqlite"))):
            if db not in dbs:
                dbs.append(db)
    return dbs


def _codex_thread_models() -> dict[str, str]:
    """Latest model per thread from all state DBs, isolated homes preferred."""
    models: dict[str, str] = {}
    updated: dict[str, int] = {}
    for db in _codex_state_dbs():
        try:
            import sqlite3
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            rows = conn.execute(
                "SELECT id, model, updated_at FROM threads "
                "WHERE archived = 0 AND model IS NOT NULL AND model != ''"
            ).fetchall()
            conn.close()
        except Exception:
            continue
        for tid, model, updated_at in rows:
            if not tid:
                continue
            up = int(updated_at or 0)
            previous = updated.get(tid)
            if previous is None or up > previous or (up == previous and _owner_isolated_home(db)):
                updated[tid] = up
                models[tid] = str(model)
    return models


def _append_codex_threads(sessions: list[dict], now: float):
    """Append active Codex threads from every candidate home's state SQLite."""
    thread_rows: dict[str, tuple[int, tuple]] = {}
    for db in _codex_state_dbs():
        try:
            import sqlite3
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            rows = conn.execute(
                "SELECT id, created_at, updated_at, cwd, title, first_user_message, "
                "tokens_used, rollout_path, model, model_provider "
                "FROM threads WHERE archived = 0 ORDER BY updated_at DESC LIMIT 50"
            ).fetchall()
            conn.close()
        except Exception:
            continue
        for row in rows:
            tid = row[0]
            if not tid:
                continue
            updated_at = int(row[2] or 0)
            previous = thread_rows.get(tid)
            if previous is None or updated_at > previous[0] or (
                updated_at == previous[0]
                and _owner_isolated_home(str(row[7] or ""))
                and not _owner_isolated_home(str(previous[1][7] or ""))
            ):
                thread_rows[tid] = (updated_at, row)

    by_sid = {str(s.get("sessionId") or ""): s for s in sessions if s.get("sessionId")}
    for tid, (_updated_at, row) in thread_rows.items():
        (created_at, updated_at, cwd, title, first_msg, tokens,
         rollout_path, model, _model_provider) = row[1], row[2], row[3], row[4], row[5], row[6], row[7], row[8], row[9]
        cwd = cwd or ""
        cwd_parts = [p for p in cwd.split("/") if p]
        entry = {
            "sessionId": tid,
            "pid": 0,
            "cwd": cwd,
            "cwdShort": cwd_parts[-1] if cwd_parts else cwd,
            "startedAt": created_at * 1000 if created_at else 0,
            "alive": (now - updated_at) < 120 if updated_at else False,
            "kind": "codex",
            "messageCount": max(1, (tokens or 0) // 800),
            "lastActivity": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(updated_at)) if updated_at else None,
            "lastUserMessage": (first_msg or title or "")[:120],
            "hasHistory": True,
            "inTmux": None,
        }
        if rollout_path and os.path.isfile(rollout_path):
            entry["jsonlPath"] = rollout_path
        if model:
            entry["model"] = str(model)
        existing = by_sid.get(tid)
        if existing is not None:
            # JSONL discovery entries carry tmux mapping; never replace a live
            # mapped session with a DB-only snapshot.
            if existing.get("inTmux") or existing.get("alive"):
                continue
            index = sessions.index(existing)
            sessions[index] = entry
        else:
            sessions.append(entry)
            by_sid[tid] = entry


def _codex_model_from_tmux_footer(tmux_name: str) -> str | None:
    """Read the model Codex itself renders in its persistent status footer."""
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", tmux_name, "-p", "-S", "-40"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except Exception:  # Pane may disappear during discovery.
        return None
    if result.returncode != 0:
        return None
    matches = _CODEX_MODEL_STATUS_RE.findall(result.stdout or "")
    return matches[-1] if matches else None


CODEX_SESSIONS_DIR = os.path.expanduser("~/.codex/sessions")
CODEX_HISTORY_FILE = os.path.expanduser("~/.codex/history.jsonl")
CODEX_SHELL_SNAPSHOTS_DIR = os.path.expanduser("~/.codex/shell_snapshots")


def _candidate_codex_homes() -> list[str]:
    """Return Codex config homes used by this service and live Codex processes.

    Live-process homes (including per-owner isolated CODEX_HOME directories
    under .moss/agent_homes) are more authoritative than the service's
    static default (~/.codex): a resumed session writes to the owner home, so
    scanning order must surface that copy before the stale global rollout.
    """
    homes: list[str] = []

    def add(path: str | None):
        if not path:
            return
        path = os.path.abspath(os.path.expanduser(path))
        if path not in homes:
            homes.append(path)

    explicit = os.environ.get("CODEX_HOME") or os.environ.get("CODEX_CONFIG_DIR")
    add(explicit)
    try:
        for pid_dir in glob.glob("/proc/[0-9]*"):
            try:
                with open(os.path.join(pid_dir, "cmdline"), "rb") as f:
                    cmdline = f.read().decode("utf-8", errors="replace").lower()
                if "codex" not in cmdline:
                    continue
                with open(os.path.join(pid_dir, "environ"), "rb") as f:
                    environ_data = f.read().decode("utf-8", errors="replace")
                for entry in environ_data.split("\0"):
                    if entry.startswith("CODEX_HOME=") or entry.startswith("CODEX_CONFIG_DIR="):
                        add(entry.split("=", 1)[1])
                    elif entry.startswith("HOME="):
                        add(os.path.join(entry[5:], ".codex"))
            except (OSError, PermissionError):
                continue
    except OSError:
        pass

    # Static defaults are last: a global rollout is only a fallback when no
    # live Codex process exposes its CODEX_HOME.
    add(os.path.dirname(CODEX_SESSIONS_DIR))
    add(os.path.join(os.environ.get("HOME", os.path.expanduser("~")), ".codex"))

    return homes


def _codex_session_dirs() -> list[str]:
    dirs: list[str] = []
    for home in _candidate_codex_homes():
        candidate = os.path.join(home, "sessions")
        if candidate not in dirs:
            dirs.append(candidate)
    return dirs


def _owner_isolated_home(path: str) -> bool:
    parts = str(path or "").split(os.sep)
    return ".moss" in parts and "agent_homes" in parts
