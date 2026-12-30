"""Listing, capturing and killing tmux sessions."""

import os
import re
import subprocess
import threading
import time

from .processes import _agent_types_by_tty, _detect_agent_type_on_tty
from .claude_discovery import discover_sessions
from .codex_common import _codex_model_from_tmux_footer


TMUX_DISCOVERY_CACHE_TTL = float(os.environ.get("MOSS_TMUX_DISCOVERY_CACHE_TTL", "2"))
_TMUX_DISCOVERY_LOCK = threading.Lock()


def _list_tmux_sessions_refresh(force_refresh: bool = False, include_claude_links: bool = False) -> list[dict]:
    """List all tmux sessions with pane details and agent detection."""
    now = time.time()
    if (
        not force_refresh
        and hasattr(list_tmux_sessions, "_cache")
        and now - list_tmux_sessions._cache_time < TMUX_DISCOVERY_CACHE_TTL
    ):
        return [dict(item) for item in list_tmux_sessions._cache]

    try:
        result = subprocess.run(
            ["tmux", "list-sessions", "-F",
             "#{session_name}\t#{session_created}\t#{session_windows}\t#{session_attached}\t#{session_activity}\t#{session_group}"
             "\t#{E:CC_AGENT_TYPE}\t#{E:ANTHROPIC_MODEL}\t#{E:CODEX_MODEL}\t#{E:MOSS_GROK_MODEL}\t#{E:MOSS_PI_MODEL}"
             "\t#{E:MOSS_FORK_PARENT_SESSION_ID}\t#{E:MOSS_FORKED_FROM}\t#{E:MOSS_HERMES_MODEL}\t#{E:MOSS_AGY_MODEL}"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return []
    except (subprocess.TimeoutExpired, FileNotFoundError):
            return []

    # Claude cross-reference scans JSONL and can dominate tmux list latency.
    # Keep tmux listing lightweight by default; agent session list carries the
    # full Claude metadata.
    claude_sessions = discover_sessions() if include_claude_links else []

    # Track seen session groups — only keep the newest member of each group
    seen_groups: dict[str, tuple[int, int]] = {}  # group -> (created, index in lines)
    lines = [l for l in result.stdout.strip().split("\n") if l.strip()]
    skip_lines: set[int] = set()
    for idx, line in enumerate(lines):
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        name = parts[0]
        created = int(parts[1]) if parts[1].isdigit() else 0
        group = parts[5] if len(parts) >= 6 else ""
        if group:
            if group in seen_groups:
                prev_created, prev_idx = seen_groups[group]
                if created > prev_created:
                    skip_lines.add(prev_idx)
                    seen_groups[group] = (created, idx)
                else:
                    skip_lines.add(idx)
            else:
                seen_groups[group] = (created, idx)

    panes_by_session: dict[str, list[tuple[str, str, str]]] = {}
    try:
        pane_result = subprocess.run(
            ["tmux", "list-panes", "-a", "-F",
             "#{session_name}\t#{pane_current_command}\t#{pane_current_path}\t#{pane_tty}"],
            capture_output=True, text=True, timeout=5,
        )
        if pane_result.returncode == 0:
            for pane_line in pane_result.stdout.strip().split("\n"):
                if not pane_line.strip():
                    continue
                pane_parts = pane_line.split("\t", 3)
                if len(pane_parts) >= 3:
                    session_name = pane_parts[0]
                    cmd = pane_parts[1]
                    path = pane_parts[2]
                    tty = pane_parts[3] if len(pane_parts) >= 4 else ""
                    panes_by_session.setdefault(session_name, []).append((cmd, path, tty))
    except (subprocess.TimeoutExpired, FileNotFoundError):
        panes_by_session = {}
    tty_agent_types = _agent_types_by_tty()

    sessions = []
    for idx, line in enumerate(lines):
        if idx in skip_lines:
            continue
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 5:
            continue
        name, created, windows, attached, activity = parts[0], parts[1], parts[2], parts[3], parts[4]

        cwd = ""
        has_agent = False
        agent_type = None

        # Read agent type/model from tmux environment first. MOSS-created
        # sessions set these values, so this avoids expensive per-pane scans.
        tmux_env = {}
        if len(parts) >= 13:
            tmux_env = {
                key: parts[index]
                for key, index in (
                    ("CC_AGENT_TYPE", 6),
                    ("ANTHROPIC_MODEL", 7),
                    ("CODEX_MODEL", 8),
                    # column 9 is the retired MOSS_GROK_MODEL; kept so indexes stay put
                    ("MOSS_PI_MODEL", 10),
                    ("MOSS_FORK_PARENT_SESSION_ID", 11),
                    ("MOSS_FORKED_FROM", 12),
                    ("MOSS_HERMES_MODEL", 13),
                    ("MOSS_AGY_MODEL", 14),
                )
                if len(parts) > index and parts[index]
            }
        else:
            try:
                env_result = subprocess.run(
                    ["tmux", "show-environment", "-t", name],
                    capture_output=True, text=True, timeout=3,
                )
                if env_result.returncode == 0:
                    for env_line in env_result.stdout.splitlines():
                        if "=" in env_line and not env_line.startswith("-"):
                            key, value = env_line.split("=", 1)
                            tmux_env[key] = value
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass
        env_agent_type = tmux_env.get("CC_AGENT_TYPE") or None
        detected_types: list[str] = []

        # Get pane details for this session
        pane_count = 0
        for cmd, path, tty in panes_by_session.get(name, []):
            pane_count += 1
            if not cwd:
                cwd = path
            detected_type = cmd if cmd in ("claude", "codex", "agy", "hermes") else (
                tty_agent_types.get(tty.removeprefix("/dev/")) if tty_agent_types is not None
                else _detect_agent_type_on_tty(tty)
            )
            if detected_type or cmd == "node":
                has_agent = True
                cwd = path
                if detected_type and detected_type not in detected_types:
                    detected_types.append(detected_type)

        # Trust CC_AGENT_TYPE only when it does not contradict the live agent
        # processes actually running in the session. A long-lived multi-window
        # tmux session can retain a stale session-level CC_AGENT_TYPE (e.g.
        # "codex") long after its windows switched to claude/agy; trusting the
        # stale env var would synthesize a ghost "tmux:<session>" card for a
        # harness that is no longer running in this session.
        if env_agent_type:
            env_matches_live = not detected_types or env_agent_type in detected_types
            if env_matches_live:
                agent_type = env_agent_type
        if has_agent:
            if not agent_type and detected_types:
                agent_type = detected_types[0]

        # Fallback: detect from process name if env var not set
        if not agent_type and has_agent:
            agent_type = "claude"
        has_claude = agent_type == "claude"
        has_codex = agent_type == "codex"
        has_agy = agent_type == "agy"
        has_hermes = agent_type == "hermes"
        model_env_key = {
            "claude": "ANTHROPIC_MODEL",
            "codex": "CODEX_MODEL",
            "agy": "MOSS_AGY_MODEL",
            "hermes": "MOSS_HERMES_MODEL",
        }.get(agent_type or "")
        current_model = tmux_env.get(model_env_key) if model_env_key else None
        if agent_type == "codex":
            current_model = _codex_model_from_tmux_footer(name) or current_model
        # Cross-reference with pre-fetched Claude sessions
        claude_session_id = None
        if has_claude:
            for cs in claude_sessions:
                if (cs.get("inTmux") or "").startswith(name + ":") and cs.get("alive"):
                    claude_session_id = cs["sessionId"]
                    break

        cwd_parts = [p for p in cwd.split("/") if p]
        cwd_short = cwd_parts[-1] if cwd_parts else cwd or name

        session_item = {
            "name": name,
            "created": int(created) if created.isdigit() else 0,
            "activity": int(activity) if activity.isdigit() else 0,
            "windowCount": int(windows) if windows.isdigit() else 1,
            "attached": attached != "0",
            "paneCount": pane_count,
            "cwd": cwd,
            "cwdShort": cwd_short,
            "hasAgent": has_agent,
            "hasClaude": has_claude,
            "hasCodex": has_codex,
            "hasAgy": has_agy,
            "hasHermes": has_hermes,
            "agentType": agent_type if has_agent else None,
            "claudeSessionId": claude_session_id,
        }
        if current_model:
            session_item["model"] = current_model
        fork_parent = tmux_env.get("MOSS_FORK_PARENT_SESSION_ID") or tmux_env.get("MOSS_FORKED_FROM")
        if fork_parent:
            session_item["forkParentSessionId"] = fork_parent
        sessions.append(session_item)

    list_tmux_sessions._cache = [dict(item) for item in sessions]
    list_tmux_sessions._cache_time = time.time()
    return sessions


def _refresh_tmux_sessions_background(include_claude_links: bool) -> None:
    """Refresh a stale tmux snapshot; the caller already acquired the lock."""
    try:
        _list_tmux_sessions_refresh(True, include_claude_links)
    finally:
        _TMUX_DISCOVERY_LOCK.release()


def list_tmux_sessions(force_refresh: bool = False, include_claude_links: bool = False) -> list[dict]:
    """List tmux sessions using single-flight stale-while-revalidate caching.

    On shared hosts even a small tmux command can be delayed by an unrelated
    process storm. Multiple harness refreshes must not amplify that into a
    MOSS-local fork storm. Once a complete snapshot exists, stale callers return
    it immediately while exactly one daemon thread refreshes it.
    """
    cached = getattr(list_tmux_sessions, "_cache", None)
    cache_time = getattr(list_tmux_sessions, "_cache_time", 0.0)
    cache_fresh = cached is not None and time.time() - cache_time < TMUX_DISCOVERY_CACHE_TTL
    if cache_fresh and not force_refresh:
        return [dict(item) for item in cached]

    if cached is not None and not force_refresh:
        if _TMUX_DISCOVERY_LOCK.acquire(blocking=False):
            threading.Thread(
                target=_refresh_tmux_sessions_background,
                args=(include_claude_links,),
                name="moss-tmux-discovery",
                daemon=True,
            ).start()
        return [dict(item) for item in cached]

    if not _TMUX_DISCOVERY_LOCK.acquire(blocking=False):
        if cached is not None:
            return [dict(item) for item in cached]
        with _TMUX_DISCOVERY_LOCK:
            cached = getattr(list_tmux_sessions, "_cache", None)
            return [dict(item) for item in (cached or [])]
    try:
        return _list_tmux_sessions_refresh(force_refresh, include_claude_links)
    finally:
        _TMUX_DISCOVERY_LOCK.release()


def kill_tmux_session(name: str) -> dict:
    """Ensure an exact tmux session is stopped; already absent is success.

    A user may have exited before MOSS's cached card refreshes. Absence is a
    completed stop, not a reason to prevent owner-authorized record cleanup.
    Infrastructure/permission errors must still fail closed.
    """
    if not name:
        return {"success": False, "error": "Session name is required"}

    try:
        check = subprocess.run(["tmux", "has-session", "-t", "=" + name],
                               capture_output=True, timeout=5)
        if check.returncode != 0:
            detail = (check.stderr or b"").decode(errors="replace")
            if any(marker in detail.lower() for marker in ("can't find session:", "no server running on", "no sessions")) or ("error connecting to" in detail.lower() and "no such file or directory" in detail.lower()):
                return {"success": True, "alreadyStopped": True, "message": "Tmux session already exited"}
            return {"success": False, "error": f"Cannot inspect tmux session: {detail[:500]}"}
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return {"success": False, "error": f"tmux error: {e}"}

    # Send Ctrl+C then /exit to gracefully stop Claude before killing tmux
    try:
        subprocess.run(["tmux", "send-keys", "-t", "=" + name, "C-c"], capture_output=True, timeout=3)
        time.sleep(0.3)
        subprocess.run(["tmux", "send-keys", "-t", "=" + name, "/exit", "Enter"], capture_output=True, timeout=3)
        time.sleep(1)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass

    try:
        subprocess.run(["tmux", "kill-session", "-t", "=" + name],
                       capture_output=True, timeout=10, check=True)
    except subprocess.CalledProcessError as e:
        # /exit (or a simultaneous manual exit) can remove it during shutdown.
        detail = (e.stderr or b"").decode(errors="replace").lower()
        if any(marker in detail for marker in ("can't find session:", "no server running on", "no sessions")):
            return {"success": True, "alreadyStopped": True, "message": "Tmux session exited during stop"}
        return {"success": False, "error": f"Failed to kill session: {e.stderr}"}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "tmux kill-session timed out"}

    return {"success": True, "message": f"Killed tmux session '{name}'"}


def capture_tmux_session(name: str, lines: int = 80) -> dict:
    """Capture recent pane output for a tmux session."""
    if not name or not re.match(r'^[a-zA-Z0-9_.-]+$', name):
        return {"success": False, "error": "Invalid session name"}
    line_count = max(1, min(int(lines or 80), 300))
    try:
        check = subprocess.run(["tmux", "has-session", "-t", name], capture_output=True, timeout=5)
        if check.returncode != 0:
            return {"success": False, "error": f"Tmux session '{name}' not found"}
        result = subprocess.run(
            ["tmux", "capture-pane", "-pt", name, "-S", f"-{line_count}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return {"success": False, "error": result.stderr or "tmux capture-pane failed"}
        return {"success": True, "name": name, "lines": line_count, "content": result.stdout}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "tmux capture-pane timed out"}
    except FileNotFoundError:
        return {"success": False, "error": "tmux not installed"}
    except Exception as e:
        return {"success": False, "error": str(e)}
