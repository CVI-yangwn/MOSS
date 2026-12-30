"""Registry for local agent harness adapters."""

from __future__ import annotations

from .base import AgentHarness, AgentSessionCreate, HarnessResult
from .builtin import ClaudeHarness, CodexHarness
from .agy import AgyHarness
from .hermes import HermesHarness


class AgentBridgeRegistry:
    def __init__(self):
        self._harnesses: dict[str, AgentHarness] = {}

    def register(self, harness: AgentHarness) -> None:
        self._harnesses[harness.name] = harness

    def get(self, name: str) -> AgentHarness | None:
        return self._harnesses.get((name or "").strip().lower())

    def names(self) -> list[str]:
        return sorted(self._harnesses)

    def capabilities(self) -> dict[str, dict]:
        return {name: harness.capabilities.public() for name, harness in sorted(self._harnesses.items())}

    def discover_sessions(self, harness: str | None = None) -> list[dict]:
        harnesses = [self.get(harness)] if harness else [self._harnesses[name] for name in self.names()]
        sessions = []
        for item in harnesses:
            if item is None:
                continue
            sessions.extend(session.public(node_id="local") for session in item.discover_sessions())
        return sessions

    def get_session(self, session_id: str, harness: str | None = None) -> dict | None:
        candidates = [self.get(harness)] if harness else [self._harnesses[name] for name in self.names()]
        for item in candidates:
            if item is None:
                continue
            session = item.get_session(session_id)
            if session:
                return session.public(node_id="local")
        return None

    def create_session(self, harness: str, spec: AgentSessionCreate) -> HarnessResult:
        item = self.get(harness)
        if not item:
            return HarnessResult(False, error=f"Unsupported harness: {harness}")
        return item.create_session(spec)

    def history(self, session_id: str, harness: str | None = None, limit: int = 200, offset: int = 0) -> dict | None:
        # Resolve the owning harness first so no adapter can hijack another
        # harness's tmux session history. Actions already resolve ownership
        # through _resolve_harness; history must do the same.
        item = self._resolve_harness(session_id, harness)
        if item is None:
            return None
        history = item.get_history(session_id, limit, offset)
        return history.public() if history else None

    def _resolve_harness(self, session_id: str, harness: str | None) -> AgentHarness | None:
        if harness:
            return self.get(harness)
        session = self.get_session(session_id)
        return self.get(session.get("harness", "")) if session else None

    def send_message(self, session_id: str, message: str, harness: str | None = None) -> HarnessResult:
        item = self._resolve_harness(session_id, harness)
        if item is None:
            return HarnessResult(False, error="Session not found")
        return item.send_message(session_id, message)

    def interrupt(self, session_id: str, harness: str | None = None) -> HarnessResult:
        item = self._resolve_harness(session_id, harness)
        if item is None:
            return HarnessResult(False, error="Session not found")
        return item.interrupt(session_id)

    def kill_session(self, session_id: str, harness: str | None = None) -> HarnessResult:
        item = self._resolve_harness(session_id, harness)
        if item is None:
            return HarnessResult(False, error="Session not found")
        return item.kill_session(session_id)

    def status(self, session_id: str, harness: str | None = None) -> dict | None:
        candidates = [self.get(harness)] if harness else [self._harnesses[name] for name in self.names()]
        for item in candidates:
            if item is None:
                continue
            status = item.get_status(session_id)
            if status:
                return status.public()
        return None


default_registry = AgentBridgeRegistry()
default_registry.register(ClaudeHarness())
default_registry.register(CodexHarness())
default_registry.register(AgyHarness())
default_registry.register(HermesHarness())
