"""Claude Code harness adapter."""

from __future__ import annotations

import json
import os
import subprocess
import uuid

from ..base import (
    AgentCapabilities,
    AgentSession,
    AgentSessionCreate,
    AgentSessionHistory,
    AgentSessionStatus,
    HarnessResult,
)
from ...sessions.claude_discovery import (
    _find_session_tmux_pane,
    discover_sessions,
    get_session_metadata,
    kill_session,
)
from ...sessions.tmux_launch import create_tmux_session
from ...sessions.ids import _validate_session_id
from ...sessions.pane_state import check_tmux_idle, check_tmux_waiting
from ...sessions.processes import is_pid_alive
from ...sessions.tmux_sessions import kill_tmux_session
from ...sessions.claude_history import parse_history
from ...sessions.tmux_input import send_terminal_input
from ...core.state import ensure_tmux_processor, tmux_queue_add
from ...services.codex_recovery import claude_transient_recovery
from .common import _session_from_raw


class ClaudeHarness:
    name = "claude"
    capabilities = AgentCapabilities(summary=True, fork=True)

    def discover_sessions(self) -> list[AgentSession]:
        from ...services import claude_headless

        items = discover_sessions()
        for sid, meta in claude_headless.list_known_sessions().items():
            existing = next((item for item in items if item.get("sessionId") == sid), None)
            if existing is not None:
                if not existing.get("ownerUserId") and meta.get("owner"):
                    existing["ownerUserId"] = meta["owner"]
                existing["headless"] = True
                existing["alive"] = True
                continue
            items.append({
                "sessionId": sid,
                "cwd": meta.get("cwd") or os.path.expanduser("~"),
                "alive": True,
                "ownerUserId": meta.get("owner", ""),
                "startedAt": meta.get("created"),
                "kind": self.name,
                "headless": True,
                "cwdShort": os.path.basename(meta.get("cwd") or "") or sid[:8],
            })
        return [_session_from_raw(item, self.name, self.capabilities) for item in items]

    def get_session(self, session_id: str) -> AgentSession | None:
        if not _validate_session_id(session_id):
            return None
        from ...services import claude_headless

        if claude_headless.is_headless_session(session_id):
            meta = claude_headless.headless_session_meta(session_id)
            cwd = meta.get("cwd") or os.path.expanduser("~")
            raw = {
                "sessionId": session_id,
                "cwd": cwd,
                "alive": True,
                "ownerUserId": meta.get("owner", ""),
                "startedAt": meta.get("created"),
                "kind": self.name,
                "headless": True,
                "cwdShort": os.path.basename(cwd) or session_id[:8],
            }
            return _session_from_raw(raw, self.name, self.capabilities)
        # Session JSON is process registration metadata and intentionally does
        # not persist an `alive` field. After resume, reading it directly made
        # the live replacement process look offline until the sidebar's full
        # discovery happened to refresh. Prefer normalized live discovery so
        # the original UUID immediately rebinds to its new tmux pane.
        live = next((item for item in discover_sessions() if item.get("sessionId") == session_id), None)
        if live:
            return _session_from_raw(live, self.name, self.capabilities)
        meta = get_session_metadata(session_id)
        if not meta:
            return None
        meta = dict(meta)
        meta.setdefault("kind", self.name)
        meta["alive"] = is_pid_alive(int(meta.get("pid") or 0))
        return _session_from_raw(meta, self.name, self.capabilities)

    @staticmethod
    def _sync_claude_source_for_fork(spec: AgentSessionCreate) -> str:
        """Refresh the authorized source in the launch home; errors fail closed."""
        from ...agent_secrets import owner_harness_home
        from ...sessions.codex_owner import _atomic_history_snapshot
        from ...sessions.claude_history import _safe_jsonl_path
        from ...sessions.ids import cwd_to_slug

        fork_id = spec.fork_source_session_id or spec.fork_session_id or ""
        if not _validate_session_id(fork_id):
            raise ValueError("Claude fork source session id is invalid")
        source = spec.fork_source_jsonl_path
        if source is None:  # Compatibility for internal callers without an authorized binding.
            source = _safe_jsonl_path(fork_id, spec.cwd or "")
        if not source or not os.path.isfile(source):
            raise ValueError("Claude fork source history file is missing")
        owner_home = owner_harness_home(spec.owner_user_id, "claude")
        # Each launch gets a distinct resume identity. A shared parent UUID
        # target can be replaced by another request before Claude reads it.
        snapshot_id = str(uuid.uuid4())
        target = os.path.join(owner_home, "projects", cwd_to_slug(spec.cwd or ""), f"{snapshot_id}.jsonl")
        _atomic_history_snapshot(source, target)
        try:
            rows = []
            with open(target, encoding="utf-8") as stream:
                for line in stream:
                    item = json.loads(line)
                    if item.get("sessionId") == fork_id:
                        item["sessionId"] = snapshot_id
                    rows.append(json.dumps(item, ensure_ascii=False) + "\n")
            with open(target, "w", encoding="utf-8") as stream:
                stream.writelines(rows)
        except Exception:
            os.unlink(target)
            raise
        return snapshot_id

    def create_session(self, spec: AgentSessionCreate) -> HarnessResult:
        if getattr(spec, "headless", False):
            from ...services import claude_headless

            result = claude_headless.create_session(
                spec.owner_user_id,
                spec.cwd,
                spec.prompt,
                bool(spec.dangerous),
                spec.name,
                spec.model,
            )
            if not result.get("success"):
                return HarnessResult(False, error=result.get("error") or "claude headless create failed")
            sid = result["sessionId"]
            return HarnessResult(True, {
                "sessionId": sid,
                "id": sid,
                "name": spec.name or f"claude-headless-{sid[:6]}",
                "headless": True,
                "harness": self.name,
                "cwd": spec.cwd,
                "ownerUserID": spec.owner_user_id,
                "alive": True,
            })
        launch_fork_id = spec.fork_session_id
        if spec.fork_session_id:
            try:
                launch_fork_id = self._sync_claude_source_for_fork(spec)
            except Exception as exc:
                return HarnessResult(False, error=f"Claude fork history preflight failed: {exc}")
        manager_kwargs = {"manager_url": spec.manager_url} if spec.manager_url else {}
        if spec.model:
            manager_kwargs["model"] = spec.model
        result = create_tmux_session(
            spec.name,
            spec.cwd,
            spec.resume_session_id,
            spec.dangerous,
            self.name,
            spec.owner_user_id,
            spec.owner_username,
            spec.prompt,
            launch_fork_id,
            spec.fork_parent_session_id or spec.fork_session_id,
            **manager_kwargs,
        )
        return HarnessResult(bool(result.get("success")), result, str(result.get("error") or ""))

    def get_history(self, session_id: str, limit: int = 200, offset: int = 0) -> AgentSessionHistory | None:
        session = self.get_session(session_id)
        if not session:
            return None
        messages = parse_history(session_id, session.cwd, limit, offset)
        return AgentSessionHistory(session_id, self.name, session.cwd, messages, len(messages) == limit)

    def send_message(self, session_id: str, message: str) -> HarnessResult:
        from ...services import claude_headless

        if claude_headless.is_headless_session(session_id):
            session = self.get_session(session_id)
            meta = claude_headless.headless_session_meta(session_id)
            owner = (session.owner_user_id if session else None) or meta.get("owner") or ""
            cwd = (session.cwd if session else None) or meta.get("cwd") or ""
            dangerous = bool(meta.get("dangerous", True))
            result = claude_headless.send_message(session_id, message, owner, cwd, dangerous, meta.get("model"))
            if not result.get("success"):
                return HarnessResult(False, error=result.get("error") or "claude headless send failed")
            return HarnessResult(True, {**result, "harness": self.name})
        session = self.get_session(session_id)
        if not session:
            return HarnessResult(False, error="Session not found")
        message = (message or "").strip()
        if not message:
            return HarnessResult(False, error="Empty message")
        cwd_short = os.path.basename(session.cwd)
        entry = tmux_queue_add(session_id, message, cwd_short)
        ensure_tmux_processor(session_id, cwd_short, check_tmux_idle, send_terminal_input)
        return HarnessResult(True, {"status": "queued", "method": "tmux", "queueId": entry["id"], "harness": self.name})

    def interrupt(self, session_id: str) -> HarnessResult:
        from ...services import claude_headless

        if claude_headless.is_headless_session(session_id):
            interrupted = claude_headless.interrupt(session_id)
            if not interrupted:
                return HarnessResult(True, {"headless": True, "harness": self.name, "note": "no running turn"})
            return HarnessResult(True, {"headless": True, "harness": self.name})
        pane, _ = _find_session_tmux_pane(session_id)
        if not pane:
            return HarnessResult(False, error="No tmux pane found")
        # Claude Code interrupts the running turn on Escape — its own footer says
        # "esc to interrupt". Ctrl-C does NOT stop a turn, and a second Ctrl-C
        # quits the CLI entirely, so never send \x03 to interrupt here.
        try:
            subprocess.run(["tmux", "send-keys", "-t", pane, "Escape"],
                           capture_output=True, timeout=3, check=True)
        except Exception as exc:
            return HarnessResult(False, error=f"tmux send Escape failed: {exc}")
        return HarnessResult(True, {"tmuxSession": pane, "harness": self.name, "key": "Escape"})

    def kill_session(self, session_id: str) -> HarnessResult:
        from ...services import claude_headless

        if claude_headless.is_headless_session(session_id):
            claude_headless.kill_session(session_id)
            claude_headless.forget_session(session_id)
            return HarnessResult(True, {"hidden": True, "headless": True, "killed": True, "harness": self.name})
        session = self.get_session(session_id)
        pane = str(session.tmux_session or "") if session else ""
        tmux_name = pane.split(":", 1)[0] if pane else ""
        result = kill_session(session_id)
        if not result.get("success"):
            return HarnessResult(False, result, str(result.get("error") or ""))
        # Session metadata points at Claude's process, but SIGTERM alone is not
        # a completed lifecycle operation: Claude can linger and its tmux shell
        # remains discoverable. Stop the exact authoritative tmux session too.
        if tmux_name:
            tmux_result = kill_tmux_session(tmux_name)
            result = {**result, "tmuxSession": tmux_name, "tmuxStopped": tmux_result}
            if not tmux_result.get("success"):
                # HarnessResult.public() merges data last; do not let the
                # successful PID signal mask a failed authoritative tmux stop.
                return HarnessResult(False, {**result, "success": False}, str(tmux_result.get("error") or "tmux stop failed"))
        return HarnessResult(True, result)

    def get_status(self, session_id: str) -> AgentSessionStatus | None:
        from ...services import claude_headless

        if not self.get_session(session_id):
            return None
        if claude_headless.is_headless_session(session_id):
            status = "busy" if claude_headless.running_pid(session_id) else "idle"
            return AgentSessionStatus(session_id, self.name, status, {"waiting": False}, None, None)
        waiting = check_tmux_waiting(session_id) or {"waiting": False}
        idle = check_tmux_idle(session_id)
        status = "waiting_for_input" if waiting.get("waiting") else ("idle" if idle else "busy")
        pane, _ = _find_session_tmux_pane(session_id)
        # A turn that died on a transient gateway error still looks "idle" -
        # surface the recovery state so the UI can show it, and let the manager
        # take the retry decision instead of the pane looking merely quiet.
        recovery = claude_transient_recovery.status_for(pane) if pane else None
        if recovery and recovery.get("status") in {"detected", "retrying", "exhausted", "send_failed"}:
            status = "rate_limited"
        return AgentSessionStatus(session_id, self.name, status, waiting, pane, recovery)
