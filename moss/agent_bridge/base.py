"""Typed contracts for plugging agent harnesses into MOSS."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class AgentCapabilities:
    chat: bool = True
    history: bool = True
    resume: bool = True
    interrupt: bool = True
    kill: bool = True
    files: bool = True
    tmux: bool = True
    stream: bool = True
    summary: bool = False
    acp: bool = False
    fork: bool = False

    def public(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class AgentMessage:
    role: str
    content: str | list | dict
    timestamp: str | None = None
    uuid: str | None = None
    raw: dict | None = None

    def public(self) -> dict:
        data = asdict(self)
        return {k: v for k, v in data.items() if v is not None}


@dataclass(frozen=True)
class AgentSession:
    harness: str
    session_id: str
    cwd: str
    alive: bool = False
    status: str = "unknown"
    title: str = ""
    tmux_session: str | None = None
    owner_user_id: str | None = None
    owner_username: str | None = None
    last_activity: str | int | float | None = None
    message_count: int = 0
    capabilities: AgentCapabilities = field(default_factory=AgentCapabilities)
    raw: dict = field(default_factory=dict)

    def global_id(self, node_id: str = "local") -> str:
        return f"{node_id}:{self.harness}:{self.session_id}"

    def public(self, node_id: str | None = None, node_name: str | None = None) -> dict:
        data = {
            "sessionId": self.session_id,
            "localSessionId": self.session_id,
            "harness": self.harness,
            "kind": self.harness,
            "cwd": self.cwd,
            "alive": self.alive,
            "status": self.status,
            "title": self.title,
            "tmuxSession": self.tmux_session,
            "ownerUserId": self.owner_user_id,
            "ownerUsername": self.owner_username,
            "lastActivity": self.last_activity,
            "messageCount": self.message_count,
            "capabilities": self.capabilities.public(),
        }
        if node_id:
            data["fleetNodeId"] = node_id
            data["globalSessionId"] = self.global_id(node_id)
        if node_name:
            data["fleetNodeName"] = node_name
        for key, value in self.raw.items():
            data.setdefault(key, value)
        return {k: v for k, v in data.items() if v is not None}


@dataclass(frozen=True)
class AgentSessionHistory:
    session_id: str
    harness: str
    cwd: str
    messages: list[dict]
    has_more: bool = False

    def public(self) -> dict:
        return {
            "success": True,
            "sessionId": self.session_id,
            "harness": self.harness,
            "kind": self.harness,
            "cwd": self.cwd,
            "messages": self.messages,
            "hasMore": self.has_more,
        }


@dataclass(frozen=True)
class AgentSessionStatus:
    session_id: str
    harness: str
    status: str
    waiting: dict = field(default_factory=lambda: {"waiting": False})
    tmux_session: str | None = None
    recovery: dict | None = None

    def public(self) -> dict:
        data = {
            "success": True,
            "sessionId": self.session_id,
            "harness": self.harness,
            "kind": self.harness,
            "status": self.status,
            "waiting": self.waiting,
            "tmuxSession": self.tmux_session,
            "recovery": self.recovery,
        }
        return {k: v for k, v in data.items() if v is not None}


@dataclass(frozen=True)
class AgentSessionCreate:
    cwd: str
    name: str | None = None
    resume_session_id: str | None = None
    dangerous: bool = False
    owner_user_id: str = ""
    owner_username: str = ""
    prompt: str | None = None
    fork_session_id: str | None = None
    fork_parent_session_id: str | None = None
    headless: bool = False
    manager_url: str = ""
    model: str | None = None
    # Authorized source identity, independent of the destination cwd or alias.
    # Adapters snapshot this binding per launch; never use a shared refreshed
    # import as the source of an asynchronously consumed native fork.
    fork_source_jsonl_path: str | None = None
    fork_source_session_id: str | None = None


@dataclass(frozen=True)
class HarnessResult:
    success: bool
    data: dict = field(default_factory=dict)
    error: str = ""

    def public(self) -> dict:
        if self.success:
            return {"success": True, **self.data}
        return {"success": False, "error": self.error or self.data.get("error") or "Unknown error", **self.data}


class AgentHarness(Protocol):
    name: str
    capabilities: AgentCapabilities

    def discover_sessions(self) -> list[AgentSession]:
        ...

    def get_session(self, session_id: str) -> AgentSession | None:
        ...

    def create_session(self, spec: AgentSessionCreate) -> HarnessResult:
        ...

    def get_history(self, session_id: str, limit: int = 200, offset: int = 0) -> AgentSessionHistory | None:
        ...

    def send_message(self, session_id: str, message: str) -> HarnessResult:
        ...

    def interrupt(self, session_id: str) -> HarnessResult:
        ...

    def kill_session(self, session_id: str) -> HarnessResult:
        ...

    def get_status(self, session_id: str) -> AgentSessionStatus | None:
        ...
