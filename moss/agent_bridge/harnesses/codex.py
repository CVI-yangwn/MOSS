"""Codex harness adapter."""

from __future__ import annotations

import hashlib
import os
import subprocess
import time

from ..base import (
    AgentCapabilities,
    AgentSession,
    AgentSessionCreate,
    AgentSessionHistory,
    AgentSessionStatus,
    HarnessResult,
)
from ...sessions.codex_discovery import discover_codex_sessions, get_codex_session_metadata
from ...sessions.tmux_launch import create_tmux_session
from ...sessions.ids import _validate_session_id
from ...sessions.pane_state import check_tmux_waiting
from ...sessions.tmux_sessions import kill_tmux_session, list_tmux_sessions
from ...sessions.codex_history import parse_codex_history
from ...sessions.codex_owner import prepare_codex_owner_history
from ...sessions.tmux_input import send_tmux_prompt
from ...agent_secrets import ensure_owner_harness_home
from ...services.codex_recovery import codex_429_recovery
from .common import (
    _clean_codex_pane_history,
    _codex_tmux_idle,
    _session_from_raw,
    _wait_for_fork_history,
)
from .discovery import _tmux_environment


class CodexHarness:
    name = "codex"
    capabilities = AgentCapabilities(summary=True, fork=True)

    @staticmethod
    def _local_id(tmux_name: str) -> str:
        return f"tmux:{tmux_name}"

    @staticmethod
    def _tmux_name(session_id: str) -> str:
        return session_id[5:] if session_id.startswith("tmux:") else session_id

    def _input_target(self, session_id: str) -> str | None:
        # Input and interrupt must not reuse the history/list cache: /new can
        # rotate the UUID while its old rollout and tmux pane still exist.
        discover_codex_sessions(force_refresh=True)
        if session_id.startswith("tmux:"):
            target = self._tmux_name(session_id)
            if target not in (getattr(discover_codex_sessions, "_unmapped_targets", {}) or {}):
                return None
            stable = (getattr(discover_codex_sessions, "_target_metadata", {}) or {}).get(target, {}).get("tmuxPaneId")
            return str(stable) if stable else None
        meta = get_codex_session_metadata(session_id)
        if not meta or not meta.get("alive") or not meta.get("inTmux"):
            return None
        return str(meta.get("tmuxPaneId") or meta.get("tmuxWindowId") or meta["inTmux"])

    @staticmethod
    def _linked_jsonl_session_for_tmux(tmux_name: str, *, exact: bool = False) -> dict | None:
        if not tmux_name:
            return None
        # Discovery accepts only a unique live footer/rollout identity. An open
        # old rollout is not evidence that its thread is still on this pane.
        matches = [item for item in discover_codex_sessions(force_refresh=True)
                   if item.get("alive") and item.get("inTmux") == tmux_name
                   and item.get("jsonlPath")]
        return matches[0] if len(matches) == 1 else None

    def _session_from_tmux(self, item: dict) -> AgentSession:
        raw = dict(item)
        raw["sessionId"] = self._local_id(item.get("name", ""))
        raw["inTmux"] = item.get("name")
        raw["alive"] = True
        raw.setdefault("messageCount", 0)
        # Bare tmux placeholder has no Codex rollout yet; never mirror tmux's
        # session-wide activity timestamp here (any window printing output bumps
        # it and would trigger false completion alerts).
        raw["lastActivity"] = None
        raw["kind"] = self.name
        return _session_from_raw(raw, self.name, self.capabilities)

    def _repair_owner_home_for_tmux(self, item: dict) -> None:
        tmux_name = item.get("name", "")
        if not tmux_name:
            return
        env = _tmux_environment(tmux_name)
        owner = env.get("CC_OWNER_USER_ID")
        if not owner:
            return
        try:
            ensure_owner_harness_home(owner, self.name, item.get("cwd") or os.path.expanduser("~"))
        except Exception:
            pass

    def discover_sessions(self) -> list[AgentSession]:
        from ...services import codex_headless

        raw_items = discover_codex_sessions()
        for item in raw_items:
            sid = item.get("sessionId")
            if sid and codex_headless.is_headless_session(sid):
                hmeta = codex_headless.headless_session_meta(sid)
                if hmeta.get("owner") and not item.get("ownerUserId"):
                    item["ownerUserId"] = hmeta["owner"]
                if hmeta.get("model"):
                    item["model"] = hmeta["model"]
                item["headless"] = True
                item["alive"] = True  # headless sessions are always interactable
        sessions = [_session_from_raw(item, self.name, self.capabilities) for item in raw_items]
        unmapped = dict(getattr(discover_codex_sessions, "_unmapped_targets", {}) or {})
        mapped_tmux = {session.tmux_session for session in sessions if session.tmux_session}
        mapped_tmux |= {str(t).split(":", 1)[0] for t in unmapped if ":" in str(t)}
        # "name:window" targets (several Codex windows in one tmux session) also
        # account for the bare session name; a placeholder card would duplicate them.
        mapped_tmux |= {str(t).split(":", 1)[0] for t in mapped_tmux if ":" in str(t)}
        for item in list_tmux_sessions():
            if item.get("agentType") != self.name:
                continue
            tmux_name = item.get("name", "")
            if not tmux_name:
                continue
            self._repair_owner_home_for_tmux(item)
            if tmux_name in mapped_tmux:
                continue
            if tmux_name in unmapped:
                continue
            if item.get("hasCodex") is False:
                continue
            sessions.append(self._session_from_tmux(item))
        for target, cwd in unmapped.items():
            sessions.append(self._session_from_window(target, cwd))
        return sessions

    def _session_from_window(self, target: str, cwd: str) -> AgentSession:
        """Card for an exact Codex target that has no rollout yet."""
        raw = {
            "sessionId": self._local_id(target), "inTmux": target, "tmuxSession": target, "alive": True,
            "cwd": cwd or os.path.expanduser("~"), "kind": self.name, "messageCount": 0,
            # No fabricated timestamp: a placeholder has no turn yet. A fresh
            # time.time() every discovery tick looked like new activity and made
            # the monitor announce a completion for a thread that never ran.
            "lastActivity": None,
            "pendingThread": True,
        }
        raw.update((getattr(discover_codex_sessions, "_target_metadata", {}) or {}).get(target, {}))
        return _session_from_raw(raw, self.name, self.capabilities)

    def get_session(self, session_id: str) -> AgentSession | None:
        if session_id.startswith("tmux:"):
            tmux_name = self._tmux_name(session_id)
            cwd = (getattr(discover_codex_sessions, "_unmapped_targets", {}) or {}).get(tmux_name)
            if cwd is not None:
                return self._session_from_window(tmux_name, cwd)
            if ":" in tmux_name:
                return None
            for item in list_tmux_sessions():
                if item.get("name") == tmux_name and item.get("agentType") == self.name:
                    return self._session_from_tmux(item)
            return None
        if not _validate_session_id(session_id):
            return None
        meta = get_codex_session_metadata(session_id)
        if not meta:
            return None
        meta = dict(meta)
        meta["kind"] = self.name
        from ...services import codex_headless
        if codex_headless.is_headless_session(session_id):
            hmeta = codex_headless.headless_session_meta(session_id)
            if hmeta.get("owner") and not meta.get("ownerUserId"):
                meta["ownerUserId"] = hmeta["owner"]
            if hmeta.get("model"):
                meta["model"] = hmeta["model"]
            meta["headless"] = True
            meta["alive"] = True
        return _session_from_raw(meta, self.name, self.capabilities)

    def create_session(self, spec: AgentSessionCreate) -> HarnessResult:
        if getattr(spec, "headless", False):
            return self._create_headless(spec)
        fork_session_id = spec.fork_session_id
        source_meta = None
        if fork_session_id and spec.fork_source_jsonl_path is not None:
            source_path = spec.fork_source_jsonl_path
            if not source_path or not os.path.isfile(source_path):
                return HarnessResult(False, error="Codex fork source history file is missing")
            from ...sessions.codex_owner import _read_codex_rollout_summary
            source_meta = {"jsonlPath": source_path}
            fork_session_id = spec.fork_source_session_id or fork_session_id
            if not _validate_session_id(fork_session_id):
                fork_session_id = str(_read_codex_rollout_summary(source_path).get("session_id") or "")
            if not _validate_session_id(fork_session_id):
                return HarnessResult(False, error="Codex fork source session id is invalid")
        elif fork_session_id and fork_session_id.startswith("tmux:"):
            tmux_name = self._tmux_name(fork_session_id)
            source_meta = _wait_for_fork_history(lambda: self._linked_jsonl_session_for_tmux(tmux_name))
            fork_session_id = str((source_meta or {}).get("sessionId") or "")
            if not fork_session_id:
                return HarnessResult(False, error="Codex history did not become durable in time; send one turn, then retry the fork")
        elif fork_session_id:
            source_meta = get_codex_session_metadata(fork_session_id, force_refresh=True)
        if fork_session_id:
            history = prepare_codex_owner_history(fork_session_id, source_meta or {}, spec.owner_user_id, for_fork=True)
            if not history.get("success"):
                return HarnessResult(False, error=history.get("error") or "Codex fork history preflight failed")
        manager_kwargs = {"manager_url": spec.manager_url} if spec.manager_url else {}
        if spec.model:
            manager_kwargs["model"] = spec.model
        if fork_session_id:
            fork_session_id = history["forkSessionId"]
            manager_kwargs["fork_source_jsonl_path"] = history["historyPath"]
        result = create_tmux_session(
            spec.name,
            spec.cwd,
            spec.resume_session_id,
            spec.dangerous,
            self.name,
            spec.owner_user_id,
            spec.owner_username,
            spec.prompt,
            fork_session_id,
            spec.fork_parent_session_id,
            **manager_kwargs,
        )
        return HarnessResult(bool(result.get("success")), result, str(result.get("error") or ""))

    def get_history(self, session_id: str, limit: int = 200, offset: int = 0) -> AgentSessionHistory | None:
        session = self.get_session(session_id)
        if not session:
            return None
        if session_id.startswith("tmux:"):
            if session.raw.get("pendingThread"):
                return AgentSessionHistory(session.session_id, self.name, session.cwd, [], False)
            tmux_name = self._tmux_name(session_id)
            linked = self._linked_jsonl_session_for_tmux(tmux_name)
            if linked:
                jsonl_path = linked.get("jsonlPath")
                messages = parse_codex_history(jsonl_path, limit, offset) if jsonl_path else []
                linked_id = linked.get("sessionId") or session.session_id
                return AgentSessionHistory(linked_id, self.name, linked.get("cwd") or session.cwd, messages, len(messages) == limit)
            try:
                result = subprocess.run(
                    ["tmux", "capture-pane", "-t", tmux_name, "-p", "-S", f"-{2000 if limit <= 0 else max(limit, 20)}"],
                    capture_output=True, text=True, timeout=5,
                )
            except (subprocess.TimeoutExpired, FileNotFoundError):
                return AgentSessionHistory(session.session_id, self.name, session.cwd, [], False)
            text = result.stdout.strip() if result.returncode == 0 else ""
            messages = []
            if text:
                content = _clean_codex_pane_history(text)
                if content:
                    digest = hashlib.md5(f"codex:{tmux_name}:pane:{content}".encode()).hexdigest()
                    messages.append({"role": "assistant", "content": content, "timestamp": None, "uuid": f"pane:{digest}"})
            return AgentSessionHistory(session.session_id, self.name, session.cwd, messages, False)
        jsonl_path = session.raw.get("jsonlPath")
        if not jsonl_path:
            return None
        messages = parse_codex_history(jsonl_path, limit, offset)
        return AgentSessionHistory(session_id, self.name, session.cwd, messages, len(messages) == limit)

    # -- headless (codex exec, no TUI) -------------------------------------
    def _create_headless(self, spec: AgentSessionCreate) -> HarnessResult:
        from ...services import codex_headless

        result = codex_headless.create_session(
            spec.owner_user_id,
            spec.cwd,
            spec.prompt,
            bool(spec.dangerous),
            spec.name,
            spec.model,
        )
        if not result.get("success"):
            return HarnessResult(False, error=result.get("error") or "codex headless create failed")
        sid = result["sessionId"]
        name = spec.name or f"codex-headless-{sid[:6]}"
        return HarnessResult(True, {
            "sessionId": sid,
            "id": sid,
            "name": name,
            "headless": True,
            "harness": self.name,
            "cwd": spec.cwd,
            "ownerUserID": spec.owner_user_id,
            "alive": True,
        })

    def send_message(self, session_id: str, message: str) -> HarnessResult:
        from ...services import codex_headless

        # Native TUI forks inherit ``originator=codex_exec`` from the snapshot,
        # so rollout metadata alone can look headless. A precise live pane is
        # authoritative and must receive the message through tmux.
        live_tmux = self._input_target(session_id)
        if not live_tmux and codex_headless.is_headless_session(session_id):
            session = self.get_session(session_id)
            meta = codex_headless.headless_session_meta(session_id)
            owner = (session.owner_user_id if session else None) or meta.get("owner") or ""
            cwd = (session.cwd if session else None) or meta.get("cwd") or ""
            dangerous = bool(meta.get("dangerous", True))
            model = meta.get("model") or None
            result = codex_headless.send_message(session_id, message, owner, cwd, dangerous, model)
            if not result.get("success"):
                return HarnessResult(False, error=result.get("error") or "codex headless send failed")
            return HarnessResult(True, {**result, "harness": self.name})
        if not self.get_session(session_id):
            return HarnessResult(False, error="Session not found")
        message = (message or "").strip()
        if not message:
            return HarnessResult(False, error="Empty message")
        if not live_tmux:
            return HarnessResult(False, error="No tmux session is precisely mapped to this Codex session.")
        result = send_tmux_prompt(live_tmux, message)
        if not result.get("success"):
            return HarnessResult(False, result, str(result.get("error") or "tmux send failed"))
        return HarnessResult(True, {**result, "tmuxSession": live_tmux, "harness": self.name})

    def interrupt(self, session_id: str) -> HarnessResult:
        from ...services import codex_headless

        if codex_headless.is_headless_session(session_id):
            interrupted = codex_headless.interrupt(session_id)
            if not interrupted:
                return HarnessResult(True, {"headless": True, "harness": self.name, "note": "no running turn"})
            return HarnessResult(True, {"headless": True, "harness": self.name})
        tmux_name = self._input_target(session_id)
        if not tmux_name:
            return HarnessResult(False, error="No tmux session found")
        # Codex TUI interrupts the running turn on Escape ("Working … esc to
        # interrupt"); Ctrl-C clears/exits instead. Send Escape to stop a turn.
        try:
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Escape"], capture_output=True, timeout=3, check=True)
        except Exception as exc:
            return HarnessResult(False, error=str(exc))
        return HarnessResult(True, {"tmuxSession": tmux_name, "harness": self.name})

    def kill_session(self, session_id: str) -> HarnessResult:
        from ...services import codex_headless

        if codex_headless.is_headless_session(session_id):
            codex_headless.kill_session(session_id)
            codex_headless.forget_session(session_id)
            discover_codex_sessions(force_refresh=True)
            return HarnessResult(True, {"hidden": True, "headless": True, "killed": True, "harness": self.name})
        live_target = self._input_target(session_id)
        if not live_target:
            return HarnessResult(False, error="No tmux pane is precisely mapped to this Codex session.")
        if session_id.startswith("tmux:"):
            tmux_name = self._tmux_name(session_id)
        else:
            meta = get_codex_session_metadata(session_id)
            tmux_name = str((meta or {}).get("inTmux") or "")
        # kill_tmux_session stops the whole tmux session. It cannot safely
        # implement a single-window Codex close in a shared session.
        if not tmux_name or ":" in tmux_name:
            return HarnessResult(False, error="Cannot close one Codex window with a session-wide stop.")
        killed = None
        if tmux_name:
            killed = kill_tmux_session(tmux_name)
            if not killed.get("success"):
                return HarnessResult(False, killed, str(killed.get("error") or ""))
        discover_codex_sessions(force_refresh=True)
        return HarnessResult(True, {"hidden": True, "tmuxSession": tmux_name, "killed": killed, "harness": self.name})

    def get_status(self, session_id: str) -> AgentSessionStatus | None:
        if not self.get_session(session_id):
            return None
        tmux_name = self._input_target(session_id)
        waiting = check_tmux_waiting(session_id, tmux_name) if tmux_name else None
        status = "waiting_for_input" if waiting and waiting.get("waiting") else (
            "idle" if tmux_name and _codex_tmux_idle(tmux_name) else "busy" if tmux_name else "history_only"
        )
        recovery = codex_429_recovery.status_for(tmux_name) if tmux_name else None
        if recovery and recovery.get("status") in {"detected", "retrying", "exhausted", "send_failed"}:
            status = "rate_limited"
        return AgentSessionStatus(
            session_id,
            self.name,
            status,
            waiting or {"waiting": False},
            tmux_name,
            recovery,
        )
