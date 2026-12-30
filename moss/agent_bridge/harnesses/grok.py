"""Grok harness adapter."""

from __future__ import annotations

import hashlib
import os
import subprocess

from ..base import (
    AgentCapabilities,
    AgentSession,
    AgentSessionCreate,
    AgentSessionHistory,
    AgentSessionStatus,
    HarnessResult,
)
from ...sessions.tmux_launch import create_tmux_session
from ...sessions.pane_state import check_tmux_waiting
from ...sessions.tmux_sessions import kill_tmux_session, list_tmux_sessions
from ...sessions.tmux_input import send_tmux_prompt
from .common import _parse_grok_pane_history, _session_from_raw
from .discovery import (
    _latest_grok_model_for_tmux,
    _tmux_environment,
)


class GrokHarness:
    name = "grok"
    capabilities = AgentCapabilities(history=True, resume=False, summary=True)

    @staticmethod
    def _local_id(tmux_name: str) -> str:
        return f"tmux:{tmux_name}"

    @staticmethod
    def _tmux_name(session_id: str) -> str:
        return session_id[5:] if session_id.startswith("tmux:") else session_id

    def _fast_tmux_session(self, session_id: str) -> AgentSession | None:
        tmux_name = self._tmux_name(session_id)
        if not tmux_name:
            return None
        try:
            result = subprocess.run(
                ["tmux", "display-message", "-p", "-t", tmux_name, "#{pane_current_path}\t#{session_activity}"],
                capture_output=True, text=True, timeout=2, check=True,
            )
        except Exception:
            return None
        cwd, _, activity = result.stdout.strip().partition("\t")
        raw = {
            "sessionId": self._local_id(tmux_name),
            "cwd": cwd or os.path.expanduser("~"),
            "cwdShort": os.path.basename(cwd or "") or tmux_name,
            "inTmux": tmux_name,
            "tmuxSession": tmux_name,
            "alive": True,
            "messageCount": 0,
            "lastActivity": activity or None,
            "kind": self.name,
        }
        env = _tmux_environment(tmux_name)
        model = _latest_grok_model_for_tmux(tmux_name, raw["cwd"]) or env.get("MOSS_GROK_MODEL")
        if model:
            raw["model"] = model
        return _session_from_raw(raw, self.name, self.capabilities)

    def _session_from_tmux(self, item: dict) -> AgentSession:
        raw = dict(item)
        raw["sessionId"] = self._local_id(item.get("name", ""))
        raw["inTmux"] = item.get("name")
        raw["alive"] = True
        raw["messageCount"] = 0
        raw["lastActivity"] = item.get("activity")
        raw["kind"] = self.name
        model = _latest_grok_model_for_tmux(item.get("name", ""), raw.get("cwd") or "") or raw.get("model")
        if model:
            raw["model"] = model
        return _session_from_raw(raw, self.name, self.capabilities)

    def discover_sessions(self) -> list[AgentSession]:
        sessions = []
        for item in list_tmux_sessions():
            if item.get("agentType") != self.name:
                continue
            sessions.append(self._session_from_tmux(item))
        return sessions

    def get_session(self, session_id: str) -> AgentSession | None:
        tmux_name = self._tmux_name(session_id)
        for item in list_tmux_sessions():
            if item.get("name") == tmux_name and item.get("agentType") == self.name:
                return self._session_from_tmux(item)
        return None

    def create_session(self, spec: AgentSessionCreate) -> HarnessResult:
        if spec.fork_session_id:
            return HarnessResult(False, error="Grok CLI does not expose a native session fork")
        manager_kwargs = {"manager_url": spec.manager_url} if spec.manager_url else {}
        result = create_tmux_session(
            spec.name,
            spec.cwd,
            spec.resume_session_id,
            spec.dangerous,
            self.name,
            spec.owner_user_id,
            spec.owner_username,
            spec.prompt,
            None,
            None,
            **manager_kwargs,
        )
        if result.get("success") and result.get("name"):
            result["sessionId"] = self._local_id(result["name"])
        return HarnessResult(bool(result.get("success")), result, str(result.get("error") or ""))

    def get_history(self, session_id: str, limit: int = 200, offset: int = 0) -> AgentSessionHistory | None:
        session = self._fast_tmux_session(session_id) if session_id.startswith("tmux:") else self.get_session(session_id)
        if not session or not session.tmux_session:
            return None
        try:
            result = subprocess.run(
                ["tmux", "capture-pane", "-t", session.tmux_session, "-p", "-S", f"-{2000 if limit <= 0 else max(limit, 20)}"],
                capture_output=True, text=True, timeout=5,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return AgentSessionHistory(session.session_id, self.name, session.cwd, [], False)
        text = result.stdout.strip() if result.returncode == 0 else ""
        messages = _parse_grok_pane_history(text, limit, offset, session.tmux_session) if text else []
        if text and not messages:
            digest = hashlib.md5(f"grok:{session.tmux_session}:pane:{text}".encode()).hexdigest()
            messages.append({"role": "assistant", "content": text, "timestamp": None, "uuid": f"pane:{digest}"})
        return AgentSessionHistory(session.session_id, self.name, session.cwd, messages, False)

    def send_message(self, session_id: str, message: str) -> HarnessResult:
        session = self.get_session(session_id)
        if not session or not session.tmux_session:
            return HarnessResult(False, error="Session not found")
        message = (message or "").strip()
        if not message:
            return HarnessResult(False, error="Empty message")
        result = send_tmux_prompt(session.tmux_session, message)
        return HarnessResult(bool(result.get("success")), result, error=result.get("error"))

    def interrupt(self, session_id: str) -> HarnessResult:
        session = self.get_session(session_id)
        if not session or not session.tmux_session:
            return HarnessResult(False, error="Session not found")
        try:
            subprocess.run(["tmux", "send-keys", "-t", session.tmux_session, "C-c"], capture_output=True, timeout=3, check=True)
        except Exception as exc:
            return HarnessResult(False, error=str(exc))
        return HarnessResult(True, {"tmuxSession": session.tmux_session, "harness": self.name})

    def kill_session(self, session_id: str) -> HarnessResult:
        session = self.get_session(session_id)
        if not session or not session.tmux_session:
            return HarnessResult(False, error="Session not found")
        result = kill_tmux_session(session.tmux_session)
        return HarnessResult(bool(result.get("success")), result, str(result.get("error") or ""))

    def get_status(self, session_id: str) -> AgentSessionStatus | None:
        session = self.get_session(session_id)
        if not session:
            return None
        waiting = check_tmux_waiting(session.session_id, session.tmux_session) or {"waiting": False}
        status = "waiting_for_input" if waiting.get("waiting") else ("idle" if session.tmux_session else "history_only")
        return AgentSessionStatus(session.session_id, self.name, status, waiting, session.tmux_session)
