"""Agent harness bridge interfaces and built-in adapters."""

from .base import (
    AgentCapabilities,
    AgentHarness,
    AgentMessage,
    AgentSession,
    AgentSessionCreate,
    AgentSessionHistory,
    AgentSessionStatus,
    HarnessResult,
)
from .registry import AgentBridgeRegistry, default_registry

__all__ = [
    "AgentCapabilities",
    "AgentHarness",
    "AgentMessage",
    "AgentSession",
    "AgentSessionCreate",
    "AgentSessionHistory",
    "AgentSessionStatus",
    "AgentBridgeRegistry",
    "HarnessResult",
    "default_registry",
]
