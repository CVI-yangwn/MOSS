"""Shared router, session lifecycle locks and resume/rescue helpers."""

import asyncio
import logging
import os
import shlex
import subprocess
import time
from fastapi import APIRouter

from ...auth import CurrentUser
from ...ownership import set_tmux_owner
from ...sessions.claude_discovery import get_session_metadata, _find_session_tmux_pane
from ...sessions.tmux_sessions import list_tmux_sessions, kill_tmux_session, capture_tmux_session
from ...sessions.tmux_launch import create_tmux_session, _minimal_tmux_env
from ...sessions.ids import _validate_session_id
from ...sessions.codex_discovery import discover_codex_sessions, find_codex_tmux_for_session
from ...sessions.codex_owner import prepare_codex_owner_history
from ...sessions.processes import tmux_has_live_agent_process
from ...core.state import tmux_queue_clear
from ...services.agents.discovery import clear_agent_session_cache, get_agent_session


log = logging.getLogger("moss")
router = APIRouter()
_SESSION_LIFECYCLE_LOCKS: dict[str, asyncio.Lock] = {}
_SESSION_RESCUE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    "persist",
    "session_rescue",
)


def _session_lifecycle_lock(session_id: str) -> asyncio.Lock:
    lock = _SESSION_LIFECYCLE_LOCKS.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _SESSION_LIFECYCLE_LOCKS[session_id] = lock
    return lock


def _safe_rescue_name(session_id: str, tmux_name: str) -> str:
    raw = f"{tmux_name}-{session_id}".strip("-") or "session"
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in raw)[:180]


def _write_session_rescue_snapshot(session_id: str, meta: dict, tmux_name: str, action: str) -> str:
    try:
        os.makedirs(_SESSION_RESCUE_DIR, exist_ok=True)
        path = os.path.join(_SESSION_RESCUE_DIR, _safe_rescue_name(session_id, tmux_name) + ".md")
        capture = capture_tmux_session(tmux_name, 300)
        pane_text = capture.get("output") or capture.get("content") or capture.get("text") or ""
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"# MOSS Session Rescue\n\n")
            f.write(f"- action: `{action}`\n")
            f.write(f"- session: `{session_id}`\n")
            f.write(f"- tmux: `{tmux_name}`\n")
            f.write(f"- cwd: `{meta.get('cwd') or ''}`\n")
            f.write(f"- capturedAt: `{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}`\n\n")
            f.write("## Last Pane Capture\n\n```text\n")
            f.write(pane_text[-60000:])
            f.write("\n```\n")
        return path
    except Exception:
        log.warning("failed to write session rescue snapshot", exc_info=True)
        return ""


def _start_rescue_tmux(session_id: str, meta: dict, tmux_name: str, reason: str, rescue_path: str) -> dict:
    cwd = meta.get("cwd") or os.path.expanduser("~")
    message = (
        "MOSS could not fully resume this session after a lifecycle operation.\n"
        f"session: {session_id}\n"
        f"reason: {reason}\n"
        f"rescue snapshot: {rescue_path or '(not available)'}\n\n"
        "The original conversation history was preserved. Start a new agent here or use the rescue snapshot to hand off context.\n"
    )
    try:
        subprocess.run(["tmux", "has-session", "-t", tmux_name], capture_output=True, timeout=3, check=True)
        return {"success": False, "error": "tmux name is still occupied", "tmux": tmux_name}
    except subprocess.CalledProcessError:
        pass
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return {"success": False, "error": str(exc), "tmux": tmux_name}
    command = f"printf %s {shlex.quote(message)}; exec bash"
    try:
        result = subprocess.run(
            ["tmux", "new-session", "-d", "-s", tmux_name, "-c", cwd, "bash", "-lc", command],
            capture_output=True,
            text=True,
            timeout=5,
            env=_minimal_tmux_env(),
        )
        if result.returncode != 0:
            return {"success": False, "error": result.stderr.strip() or "failed to create rescue tmux", "tmux": tmux_name}
        return {"success": True, "tmux": tmux_name, "rescuePath": rescue_path}
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return {"success": False, "error": str(exc), "tmux": tmux_name}


def _tmux_session_name_from_pane(pane: str) -> str:
    return (pane or "").split(":", 1)[0]


def _tmux_env_value(tmux_name: str, key: str) -> str:
    """Read a single tmux environment variable for a session ('' if unset)."""
    if not tmux_name or not key:
        return ""
    try:
        result = subprocess.run(
            ["tmux", "show-environment", "-t", tmux_name, key],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return ""
        line = result.stdout.strip()
        if line.startswith(key + "="):
            return line[len(key) + 1:]
        if line.startswith("-" + key):
            return ""
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    return ""


def _tmux_for_resume_marker(session_id: str) -> str | None:
    """Find a tmux whose previously resumed Codex process has exited."""
    try:
        listed = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if listed.returncode != 0:
            return None
        for name in listed.stdout.splitlines():
            if not name:
                continue
            marked = subprocess.run(
                ["tmux", "show-environment", "-t", name, "MOSS_RESUME_SESSION_ID"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if marked.returncode == 0 and marked.stdout.strip() == f"MOSS_RESUME_SESSION_ID={session_id}":
                return name
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return None


def _session_owner(meta: dict, user) -> tuple[str, str]:
    return (
        meta.get("ownerUserId") or user.user_id,
        meta.get("ownerUsername") or user.username,
    )


def _owner_user(meta: dict, user) -> CurrentUser:
    owner_user_id, owner_username = _session_owner(meta, user)
    return CurrentUser(owner_user_id, owner_username, True)


async def _recreate_resumed_tmux(
    session_id: str,
    meta: dict,
    user: CurrentUser,
    tmux_name: str,
    agent_type: str,
) -> dict:
    """Restart one tmux-backed harness and restore it if replacement fails."""
    if agent_type == "codex":
        if ":" in tmux_name:
            return {"success": False, "error": "Cannot restart one Codex window as a tmux session",
                    "failedStage": "locate-tmux", "sessionPreserved": True}
        try:
            windows = await asyncio.to_thread(subprocess.run,
                ["tmux", "list-windows", "-t", tmux_name, "-F", "#{window_id}"],
                capture_output=True, text=True, timeout=5)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            windows = None
        if not windows or windows.returncode != 0 or len(windows.stdout.splitlines()) != 1:
            return {"success": False, "error": "Codex tmux session does not have exactly one window",
                    "failedStage": "locate-tmux", "sessionPreserved": True}
    async with _session_lifecycle_lock(session_id):
        rescue_path = _write_session_rescue_snapshot(session_id, meta, tmux_name, f"reload-{agent_type}")
        try:
            restarted = await _recreate_resumed_tmux_unlocked(session_id, meta, user, tmux_name, agent_type)
        except Exception as exc:  # noqa: BLE001
            restarted = {"success": False, "error": str(exc), "failedStage": "restart"}
        if restarted.get("success"):
            restarted.setdefault("rescuePath", rescue_path)
            return restarted
        if restarted.get("preservedTmux"):
            restarted.update({
                "rollbackAttempted": False,
                "rolledBack": False,
                "sessionPreserved": True,
                "rescuePath": rescue_path,
            })
            return restarted

        cleanup = await asyncio.to_thread(kill_tmux_session, tmux_name)
        await asyncio.sleep(0.5)
        try:
            rollback = await _start_resumed_tmux_unlocked(session_id, meta, user, tmux_name, agent_type)
        except Exception as exc:  # noqa: BLE001
            rollback = {"success": False, "error": str(exc), "failedStage": "rollback-resume"}
        restarted.update({
            "rollbackAttempted": True,
            "rollbackCleanup": cleanup,
            "rollbackResume": rollback,
            "rolledBack": bool(rollback.get("success")),
            "sessionPreserved": bool(rollback.get("success")),
            "rescuePath": rescue_path,
        })
        if not rollback.get("success"):
            rescue = await asyncio.to_thread(
                _start_rescue_tmux,
                session_id,
                meta,
                tmux_name,
                rollback.get("error") or restarted.get("error") or "resume failed",
                rescue_path,
            )
            restarted["rescueTmux"] = rescue
            restarted["sessionPreserved"] = bool(rescue.get("success"))
        return restarted


async def _recreate_resumed_tmux_unlocked(
    session_id: str,
    meta: dict,
    user: CurrentUser,
    tmux_name: str,
    agent_type: str,
) -> dict:
    resume_history = None
    if agent_type == "codex":
        owner_user_id, _owner_username = _session_owner(meta, user)
        resume_history = await asyncio.to_thread(
            prepare_codex_owner_history,
            session_id,
            meta,
            owner_user_id,
        )
        if not resume_history.get("success"):
            return {
                "success": False,
                "error": resume_history.get("error") or "Codex resume preflight failed",
                "failedStage": "resume-preflight",
                "preservedTmux": tmux_name,
            }
    tmux_queue_clear(session_id)
    kill_result = await asyncio.to_thread(kill_tmux_session, tmux_name)
    if not kill_result.get("success"):
        return {
            "success": False,
            "error": f"Failed to stop tmux session: {kill_result.get('error') or kill_result}",
            "failedStage": "stop",
            "preservedTmux": tmux_name,
        }
    await asyncio.sleep(0.5)
    restarted = await _start_resumed_tmux_unlocked(session_id, meta, user, tmux_name, agent_type)
    if resume_history:
        restarted["resumeHistory"] = resume_history
    return restarted


async def _start_resumed_tmux_unlocked(
    session_id: str,
    meta: dict,
    user: CurrentUser,
    tmux_name: str,
    agent_type: str,
) -> dict:
    """Start and verify a replacement tmux session without stopping one."""
    owner_user_id, owner_username = _session_owner(meta, user)
    resume_id = session_id if _validate_session_id(session_id) else None
    create_kwargs = {}
    fork_parent_session_id = str(
        meta.get("forkParentSessionId") or meta.get("forkedFrom") or ""
    ).strip()
    if fork_parent_session_id:
        create_kwargs["fork_parent_session_id"] = fork_parent_session_id
    recreate = await asyncio.to_thread(
        create_tmux_session,
        tmux_name,
        meta.get("cwd", os.path.expanduser("~")),
        resume_id,
        True,
        agent_type,
        owner_user_id,
        owner_username,
        **create_kwargs,
    )
    if not recreate.get("success"):
        return {
            "success": False,
            "error": f"Failed to resume {agent_type}: {recreate.get('error') or recreate}",
            "failedStage": "resume-create",
        }
    try:
        await asyncio.to_thread(set_tmux_owner, tmux_name, _owner_user(meta, user))
    except Exception:
        pass
    clear_agent_session_cache()
    ready = await _wait_for_session_reconnect(session_id, agent_type, tmux_name)
    if not ready:
        process_alive = await asyncio.to_thread(tmux_has_live_agent_process, tmux_name, agent_type)
        if process_alive:
            return {
                "success": True,
                "sessionId": session_id,
                "resumeSessionId": resume_id,
                "tmux": tmux_name,
                "pane": f"{tmux_name}:0.0",
                "agentType": agent_type,
                "reconnectPending": True,
                "sessionPreserved": True,
                "warning": f"{agent_type} process is live but MOSS discovery has not mapped it yet",
            }
        return {
            "success": False,
            "error": f"{agent_type} tmux was recreated but the session did not reconnect",
            "failedStage": "resume-reconnect",
            "sessionId": session_id,
            "tmux": tmux_name,
        }
    return {
        "success": True,
        "sessionId": session_id,
        "resumeSessionId": resume_id,
        "tmux": tmux_name,
        "pane": f"{tmux_name}:0.0",
        "agentType": agent_type,
    }


async def _wait_for_session_reconnect(
    session_id: str,
    agent_type: str,
    tmux_name: str,
    timeout_seconds: float = 15.0,
) -> bool:
    """Wait until Agent Bridge resolves the replacement process and tmux."""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while True:
        clear_agent_session_cache()
        meta = await asyncio.to_thread(get_agent_session, session_id, agent_type)
        linked_tmux = str((meta or {}).get("tmuxSession") or (meta or {}).get("inTmux") or "")
        linked = meta and meta.get("alive") and _tmux_session_name_from_pane(linked_tmux) == tmux_name
        process_alive = await asyncio.to_thread(tmux_has_live_agent_process, tmux_name, agent_type)
        if linked and process_alive:
            return True
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.5)


async def _resumable_target(session_id: str, harness: str) -> tuple[dict | None, str | None]:
    if harness == "codex":
        if session_id.startswith("tmux:"):
            tmux_name = session_id[5:]
            tmux = next((item for item in await asyncio.to_thread(list_tmux_sessions, True) if item.get("name") == tmux_name), None)
            if not tmux:
                return None, None
            return {
                "sessionId": session_id,
                "cwd": tmux.get("cwd") or os.path.expanduser("~"),
                "ownerUserId": tmux.get("ownerUserId"),
                "ownerUsername": tmux.get("ownerUsername"),
                "kind": "codex",
            }, tmux_name
        sessions = await asyncio.to_thread(discover_codex_sessions, True)
        meta = next((item for item in sessions if item.get("sessionId") == session_id), None)
        tmux_name = await asyncio.to_thread(find_codex_tmux_for_session, session_id) if meta else None
        if meta and not tmux_name:
            tmux_name = await asyncio.to_thread(_tmux_for_resume_marker, session_id)
        return meta, tmux_name
    meta = await asyncio.to_thread(get_session_metadata, session_id)
    if not meta:
        return None, None
    pane, _ = await asyncio.to_thread(_find_session_tmux_pane, session_id)
    return meta, _tmux_session_name_from_pane(pane or "") or None
