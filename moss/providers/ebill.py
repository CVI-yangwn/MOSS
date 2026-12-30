"""Canonical EBill provider policy.

This module is intentionally dependency-free.  It owns provider identity, URL
normalization, protocol names and harness-facing provider IDs, but does not read
or migrate owner configuration.  Existing sessions therefore keep their
launch-time environment until an owner explicitly creates or reconfigures a
session.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from urllib.parse import urlsplit, urlunsplit


class ModelProtocol(str, Enum):
    """Wire protocols exposed by model gateways."""

    ANTHROPIC_MESSAGES = "anthropic-messages"
    OPENAI_RESPONSES = "openai-responses"
    OPENAI_CHAT = "openai-chat"


@dataclass(frozen=True, slots=True)
class EbillProvider:
    """Single source of truth for EBill endpoint and identity conventions."""

    provider_id: str = "ebill"
    hostname: str = "ebill.baidu-int.com"
    origin: str = "http://ebill.baidu-int.com"

    @property
    def openai_base_url(self) -> str:
        return f"{self.origin}/v1"

    @property
    def anthropic_base_url_default(self) -> str:
        return self.origin

    def is_endpoint(self, base_url: str, provider_id: str = "") -> bool:
        """Return whether a config explicitly or structurally identifies EBill."""
        if (provider_id or "").strip().lower() == self.provider_id:
            return True
        try:
            return self.has_trusted_host(base_url)
        except ValueError:
            return False

    def has_trusted_host(self, base_url: str) -> bool:
        """Require the exact EBill host for calls to EBill-only admin APIs."""
        try:
            return (urlsplit((base_url or "").strip()).hostname or "").lower() == self.hostname
        except ValueError:
            return False

    def openai_api_root(self, base_url: str) -> str:
        """Ensure one terminal ``/v1`` while preserving custom path prefixes."""
        value = (base_url or "").strip()
        if not value:
            return "/v1"
        parts = urlsplit(value)
        path = parts.path.rstrip("/")
        if not path.lower().endswith("/v1"):
            path = f"{path}/v1"
        return urlunsplit((parts.scheme, parts.netloc, path or "/v1", parts.query, parts.fragment))

    def anthropic_api_root(self, base_url: str) -> str:
        """Remove one terminal ``/v1`` because Claude appends it itself."""
        value = (base_url or "").strip()
        if not value:
            return value
        parts = urlsplit(value)
        path = parts.path.rstrip("/")
        if path.lower().endswith("/v1"):
            path = path[:-3]
        return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))

    def api_root(self, base_url: str, protocol: ModelProtocol) -> str:
        if protocol == ModelProtocol.ANTHROPIC_MESSAGES:
            return self.anthropic_api_root(base_url)
        return self.openai_api_root(base_url)

    def api_url(self, base_url: str, protocol: ModelProtocol, resource: str) -> str:
        root = self.api_root(base_url, protocol)
        parts = urlsplit(root)
        path = f"{parts.path.rstrip('/')}/{resource.lstrip('/')}"
        return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))

    def models_url(self, base_url: str) -> str:
        return self.api_url(base_url, ModelProtocol.OPENAI_RESPONSES, "models")

    def provider_id_for_harness(
        self,
        harness: str,
        *,
        configured_id: str = "",
        base_url: str = "",
        profile_name: str = "",
    ) -> str:
        """Render a legal provider ID without changing persisted legacy config."""
        harness = (harness or "").strip().lower()
        configured = (configured_id or "").strip()
        if harness == "codex":
            provider = configured or self.provider_id
            if provider.lower() in {"openai", "azure", "ollama"} and base_url:
                provider = self.provider_id if self.has_trusted_host(base_url) else f"{provider}-custom"
            # Codex table headers use the provider ID as a bare TOML key. Keep
            # legacy legal IDs byte-identical and slug unsafe values so a label
            # cannot inject or corrupt another table.
            safe = re.sub(r"[^A-Za-z0-9_-]+", "-", provider).strip("-_")
            return safe or self.provider_id
        if harness in {"pi", "dell-pi"}:
            slug = re.sub(r"[^a-z0-9_-]+", "-", profile_name.strip().lower()).strip("-_")
            return f"ebill-{slug or 'default'}"
        return configured or self.provider_id

    @staticmethod
    def catalog_endpoint_type(protocol: ModelProtocol) -> str:
        return "anthropic" if protocol == ModelProtocol.ANTHROPIC_MESSAGES else "openai"

    @staticmethod
    def codex_wire_api(protocol: ModelProtocol) -> str:
        if protocol != ModelProtocol.OPENAI_RESPONSES:
            raise ValueError(f"Codex does not support protocol {protocol}")
        return "responses"

    @staticmethod
    def pi_api_name(protocol: ModelProtocol) -> str:
        return {
            ModelProtocol.ANTHROPIC_MESSAGES: "anthropic-messages",
            ModelProtocol.OPENAI_RESPONSES: "openai-responses",
            ModelProtocol.OPENAI_CHAT: "openai-completions",
        }[protocol]

    @staticmethod
    def grok_backend_name(protocol: ModelProtocol) -> str:
        return {
            ModelProtocol.ANTHROPIC_MESSAGES: "messages",
            ModelProtocol.OPENAI_RESPONSES: "responses",
            ModelProtocol.OPENAI_CHAT: "chat_completions",
        }[protocol]

    @staticmethod
    def request_model_id(harness: str, model_id: str) -> str:
        if (harness or "").strip().lower() == "claude":
            return re.sub(r"-kiro$", "", model_id or "")
        return model_id


EBILL = EbillProvider()
