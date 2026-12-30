"""Generic TUI → headless (RPC) conversion for MOSS harnesses.

Turns a live (or history-only) TUI session into a headless one while keeping
the underlying session id and conversation intact:

    pi      → tear down the TUI tmux pane, then relaunch the SAME tmux name as
              a long-running headless RPC resumed with ``--session <sid>``
              (fifo-driven JSON protocol). The MOSS-local id ``tmux:<name>``
              stays stable, so the sidebar row keeps its identity.
    claude  → tear down the TUI process (flushes its jsonl), then adopt the
              sid so later turns run one-shot via ``claude -p --resume <sid>``.
    codex   → tear down the TUI process (flushes its rollout), then adopt the
              sid so later turns run one-shot via ``codex exec resume <sid>``.

The orchestration in :func:`convert_to_headless` is harness-agnostic:

    resolve session → detect real sid + resume metadata → graceful TUI kill
    → harness-specific headless resume/adopt → refresh discovery caches.

A new harness (e.g. deepseek) only needs to implement two hooks and register
them::

    register(
        "deepseek",
        detect=_ds_detect,   # session dict -> {session_id, cwd, ...} | None
        convert=_ds_convert, # session, info, user, model -> result dict
    )
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from ..agent_bridge.base import AgentSessionCreate
from ..ownership import can_manage_session
from ..sessions.tmux_launch import _minimal_tmux_env
from .agents.discovery import clear_agent_session_cache, get_agent_session
from .session_lifecycle_audit import audit_lifecycle

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# Serializes TUI -> headless conversions: concurrent conversions of different
# sessions race on the shared pi RPC registry (and on tmux teardown/relaunch),
# so run one conversion at a time.
_CONVERT_LOCK = threading.Lock()


@dataclass(frozen=True)
class Converter:
    detect: Callable[[dict], Optional[dict]]
    convert: Callable[[dict, dict, object, Optional[str]], dict]
    label: str = ""


_CONVERTERS: dict[str, Converter] = {}
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_HEADLESS_RESCUE_DIR = os.path.join(_ROOT, "persist", "session_rescue")


def register(harness: str, detect: Callable[[dict], Optional[dict]], convert: Callable, label: str = "") -> None:
    """Register the TUI→headless converter hooks for a harness."""
    _CONVERTERS[str(harness).strip().lower()] = Converter(detect, convert, label or str(harness))


def supported_harnesses() -> list[str]:
    """Harness names that can be converted from TUI to headless."""
    return sorted(_CONVERTERS)


def _safe_rescue_name(session_id: str, tmux_name: str) -> str:
    raw = f"headless-{tmux_name}-{session_id}".strip("-") or "headless-session"
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in raw)[:180]


def _write_rescue_snapshot(session_id: str, meta: dict, tmux_name: str, effective: str) -> str:
    try:
        from ..sessions.tmux_sessions import capture_tmux_session

        os.makedirs(_HEADLESS_RESCUE_DIR, exist_ok=True)
        path = os.path.join(_HEADLESS_RESCUE_DIR, _safe_rescue_name(session_id, tmux_name) + ".md")
        capture = capture_tmux_session(tmux_name, 300)
        pane_text = capture.get("output") or capture.get("content") or capture.get("text") or ""
        with open(path, "w", encoding="utf-8") as f:
            f.write("# MOSS Headless Conversion Rescue\n\n")
            f.write(f"- harness: `{effective}`\n")
            f.write(f"- session: `{session_id}`\n")
            f.write(f"- tmux: `{tmux_name}`\n")
            f.write(f"- cwd: `{meta.get('cwd') or ''}`\n")
            f.write(f"- capturedAt: `{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}`\n\n")
            f.write("## Last Pane Capture\n\n```text\n")
            f.write(pane_text[-60000:])
            f.write("\n```\n")
        return path
    except Exception:
        return ""


def _start_rescue_tmux(session_id: str, meta: dict, tmux_name: str, reason: str, rescue_path: str) -> dict:
    cwd = str(meta.get("cwd") or os.path.expanduser("~"))
    message = (
        "MOSS could not complete TUI to headless conversion.\n"
        f"session: {session_id}\n"
        f"reason: {reason}\n"
        f"rescue snapshot: {rescue_path or '(not available)'}\n\n"
        "The durable conversation history was preserved. Start a new agent here or use the rescue snapshot to hand off context.\n"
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


# ---------------------------------------------------------------------------
# generic orchestration
# ---------------------------------------------------------------------------

def _kill_tui_tmux(meta: dict) -> None:
    """Gracefully stop the TUI tmux pane so its jsonl is flushed and its name
    is freed for a headless relaunch."""
    tmux = meta.get("tmuxSession")
    if not tmux:
        return
    from ..sessions.tmux_sessions import kill_tmux_session

    kill_tmux_session(tmux)
    # Give the pane a moment to fully release the name before a harness
    # re-creates a headless session with the same name (pi case).
    time.sleep(0.5)


def convert_to_headless(
    session_id: str,
    harness: str | None = None,
    user: object | None = None,
    model: str | None = None,
) -> dict:
    """Convert a TUI session to headless mode, preserving its identity.

    Returns a public result dict. The TUI process is torn down only after the
    underlying session id / history is resolved, so a session that cannot be
    resumed is left untouched.
    """
    with _CONVERT_LOCK:
        meta = get_agent_session(session_id, harness)
        if not meta:
            return {"success": False, "error": "Session not found"}
        if user and not can_manage_session(meta, user):
            return {"success": False, "error": "Forbidden"}
        effective = str(meta.get("harness") or meta.get("kind") or harness or "").lower()
        converter = _CONVERTERS.get(effective)
        if converter is None:
            return {"success": False, "error": f"No TUI→headless converter for {effective or 'unknown'}"}
        if meta.get("headless") or meta.get("headlessRpc"):
            return {"success": False, "error": "Session is already headless"}

        info = converter.detect(meta)
        if not info:
            return {
                "success": False,
                "error": f"Could not resolve the underlying {effective} session id (no durable history found); nothing was changed",
            }

        tmux_name = str(meta.get("tmuxSession") or "")
        rescue_path = _write_rescue_snapshot(session_id, meta, tmux_name, effective) if tmux_name else ""
        _kill_tui_tmux(meta)
        try:
            result = converter.convert(meta, info, user, model)
        finally:
            clear_agent_session_cache()
        if result.get("success"):
            result["convertedToHeadless"] = True
            result["headless"] = True
            result.setdefault("harness", effective)
        else:
            result["note"] = "The TUI process was already stopped; retry the conversion or re-create the session if the headless launch failed."
            if tmux_name:
                rescue = _start_rescue_tmux(session_id, meta, tmux_name, result.get("error") or "conversion failed", rescue_path)
                result["rescueTmux"] = rescue
                result["sessionPreserved"] = bool(rescue.get("success"))
                result["rescuePath"] = rescue_path
                audit_lifecycle(
                    "convert-headless-rescue",
                    user,
                    None,
                    sessionId=session_id,
                    harness=effective,
                    tmux=tmux_name,
                    success=bool(rescue.get("success")),
                    rescuePath=rescue_path,
                )
        return result


# ---------------------------------------------------------------------------
# claude converter
# ---------------------------------------------------------------------------

def _claude_detect(meta: dict) -> Optional[dict]:
    """Claude TUI sessions are already keyed by their real UUID."""
    sid = str(meta.get("sessionId") or "").strip()
    if not UUID_RE.fullmatch(sid):
        return None
    return {
        "session_id": sid,
        "cwd": str(meta.get("cwd") or ""),
        "model": str(meta.get("model") or "").strip() or None,
        "name": str(meta.get("name") or meta.get("title") or "") or None,
    }


def _claude_convert(meta: dict, info: dict, user, model: Optional[str]) -> dict:
    from ..services import claude_headless

    owner = str(getattr(user, "user_id", "") or meta.get("ownerUserId") or "")
    name = info.get("name") or f"claude-headless-{info['session_id'][:6]}"
    claude_headless.adopt_session(
        info["session_id"],
        {
            "name": name,
            "cwd": info["cwd"],
            "owner": owner,
            "dangerous": True,
            "model": model or info.get("model") or "",
        },
    )
    return {
        "success": True,
        "sessionId": info["session_id"],
        "id": info["session_id"],
        "headless": True,
        "harness": "claude",
        "cwd": info["cwd"],
        "name": name,
    }


# ---------------------------------------------------------------------------
# codex converter
# ---------------------------------------------------------------------------

def _codex_detect(meta: dict) -> Optional[dict]:
    """Codex sessions may be keyed by UUID or by ``tmux:<name>``; resolve the
    real thread id from the linked rollout jsonl when needed."""
    sid = str(meta.get("sessionId") or "").strip()
    tmux_name = str(meta.get("tmuxSession") or "").strip()
    if sid.startswith("tmux:"):
        tmux_name = sid[5:]
        sid = ""
    if not UUID_RE.fullmatch(sid):
        if not tmux_name:
            return None
        from ..agent_bridge.harnesses.codex import CodexHarness

        linked = CodexHarness._linked_jsonl_session_for_tmux(tmux_name) or {}
        sid = str(linked.get("sessionId") or "")
        if not UUID_RE.fullmatch(sid):
            return None
        if not meta.get("cwd"):
            meta = {**meta, "cwd": linked.get("cwd") or ""}
    return {
        "session_id": sid,
        "cwd": str(meta.get("cwd") or ""),
        "model": str(meta.get("model") or "").strip() or None,
        "name": str(meta.get("name") or meta.get("title") or "") or None,
    }


def _codex_convert(meta: dict, info: dict, user, model: Optional[str]) -> dict:
    from ..services import codex_headless

    owner = str(getattr(user, "user_id", "") or meta.get("ownerUserId") or "")
    name = info.get("name") or f"codex-headless-{info['session_id'][:6]}"
    codex_headless.adopt_session(
        info["session_id"],
        {
            "name": name,
            "cwd": info["cwd"],
            "owner": owner,
            "dangerous": True,
            "model": model or info.get("model") or "",
        },
    )
    # Persist the owner so session-level auth (can_write/can_manage) keeps
    # working for the adopted sid even before its rollout jsonl is durable.
    try:
        from ..ownership import bind_session_owner

        username = owner.split(":", 1)[-1] if ":" in owner else owner
        bind_session_owner(info["session_id"], {"user_id": owner, "username": username})
    except Exception:  # noqa: BLE001
        pass
    return {
        "success": True,
        "sessionId": info["session_id"],
        "id": info["session_id"],
        "headless": True,
        "harness": "codex",
        "cwd": info["cwd"],
        "name": name,
    }


register("claude", _claude_detect, _claude_convert)
register("codex", _codex_detect, _codex_convert)
