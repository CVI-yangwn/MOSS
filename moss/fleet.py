"""Multi-node MOSS control plane primitives."""

from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from .agent_bridge import default_registry
from .core.node import probe_local_node


FLEET_NAMESPACE = "moss"
FLEET_REGISTRY_NAME = "moss-fleet-registry"
NODE_ID_FILE = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "node_id")
_NODE_ID_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _node_id() -> str:
    explicit = os.environ.get("MOSS_NODE_ID", "").strip()
    if explicit:
        return _NODE_ID_RE.sub("-", explicit).strip("-")
    try:
        if os.path.isfile(NODE_ID_FILE):
            saved = open(NODE_ID_FILE).read().strip()
            if saved:
                return saved
        os.makedirs(os.path.dirname(NODE_ID_FILE), exist_ok=True)
        hostname = _NODE_ID_RE.sub("-", socket.gethostname()).strip("-") or "moss-node"
        saved = f"{hostname}-{uuid.uuid4().hex[:8]}"
        with open(NODE_ID_FILE, "w") as f:
            f.write(saved)
        return saved
    except OSError:
        return _NODE_ID_RE.sub("-", socket.gethostname()).strip("-") or "moss-node"


def validate_base_url(value: str) -> str:
    parsed = urlparse((value or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("MOSS advertise URL must be an http(s) URL with a hostname")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("MOSS advertise URL must not contain credentials, query, or fragment")
    return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")


@dataclass(frozen=True)
class FleetConfig:
    mode: str
    node_id: str
    node_name: str
    advertise_url: str
    ray_address: str
    namespace: str
    registry_name: str
    heartbeat_seconds: float
    ttl_seconds: float
    request_timeout_seconds: float
    cluster_secret: str
    disable_background_tasks: bool

    @classmethod
    def from_env(cls) -> "FleetConfig":
        mode = os.environ.get("MOSS_FLEET_MODE", "standalone").strip().lower()
        if mode not in {"standalone", "controller", "worker"}:
            mode = "standalone"
        port = int(os.environ.get("MOSS_PORT", "8602") or 8602)
        local_ip = probe_local_node(include_gpu=False).get("ip") or "127.0.0.1"
        advertise = os.environ.get("MOSS_ADVERTISE_URL", f"http://{local_ip}:{port}")
        return cls(
            mode=mode,
            node_id=_node_id(),
            node_name=os.environ.get("MOSS_NODE_NAME", socket.gethostname()).strip() or socket.gethostname(),
            advertise_url=validate_base_url(advertise),
            ray_address=os.environ.get("MOSS_RAY_ADDRESS", "auto").strip() or "auto",
            namespace=os.environ.get("MOSS_RAY_NAMESPACE", FLEET_NAMESPACE).strip() or FLEET_NAMESPACE,
            registry_name=os.environ.get("MOSS_RAY_REGISTRY", FLEET_REGISTRY_NAME).strip() or FLEET_REGISTRY_NAME,
            heartbeat_seconds=max(2.0, float(os.environ.get("MOSS_FLEET_HEARTBEAT_SECONDS", "10"))),
            ttl_seconds=max(5.0, float(os.environ.get("MOSS_FLEET_TTL_SECONDS", "45"))),
            request_timeout_seconds=max(1.0, float(os.environ.get("MOSS_FLEET_REQUEST_TIMEOUT", "8"))),
            cluster_secret=os.environ.get("MOSS_CLUSTER_SECRET", ""),
            disable_background_tasks=_bool_env("MOSS_DISABLE_BACKGROUND_TASKS", False),
        )


class NodeRegistry:
    """Lease-based node registry used locally and inside the optional Ray actor."""

    def __init__(self, ttl_seconds: float = 45.0):
        self.ttl_seconds = ttl_seconds
        self.nodes: dict[str, dict[str, Any]] = {}

    def register(self, record: dict[str, Any]) -> dict[str, Any]:
        node_id = str(record.get("node_id") or "").strip()
        if not node_id:
            raise ValueError("node_id is required")
        record = dict(record)
        record["base_url"] = validate_base_url(str(record.get("base_url") or ""))
        now = time.time()
        lease_id = uuid.uuid4().hex
        record.update({"node_id": node_id, "lease_id": lease_id, "registered_at": now, "last_seen": now})
        self.nodes[node_id] = record
        return {"node_id": node_id, "lease_id": lease_id, "ttl_seconds": self.ttl_seconds}

    def heartbeat(self, node_id: str, lease_id: str, patch: dict[str, Any] | None = None) -> bool:
        current = self.nodes.get(node_id)
        if not current or current.get("lease_id") != lease_id:
            return False
        current["last_seen"] = time.time()
        if patch:
            for key in ("capabilities", "version", "metrics", "harnesses"):
                if key in patch:
                    current[key] = patch[key]
        return True

    def list_nodes(self) -> list[dict[str, Any]]:
        now = time.time()
        result = []
        for record in self.nodes.values():
            item = dict(record)
            age = max(0.0, now - float(item.get("last_seen") or 0.0))
            item["heartbeat_age_seconds"] = round(age, 1)
            item["status"] = "online" if age <= self.ttl_seconds else "offline"
            item.pop("lease_id", None)
            result.append(item)
        return sorted(result, key=lambda item: (item.get("status") != "online", item.get("name") or item["node_id"]))

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        return next((node for node in self.list_nodes() if node.get("node_id") == node_id), None)


def _ray_registry_class(ray_module):
    @ray_module.remote(num_cpus=0, max_restarts=-1, max_task_retries=-1)
    class MossFleetRegistry:
        def __init__(self, ttl_seconds: float):
            self.registry = NodeRegistry(ttl_seconds)

        def register(self, record: dict[str, Any]) -> dict[str, Any]:
            return self.registry.register(record)

        def heartbeat(self, node_id: str, lease_id: str, patch: dict[str, Any] | None = None) -> bool:
            return self.registry.heartbeat(node_id, lease_id, patch)

        def list_nodes(self) -> list[dict[str, Any]]:
            return self.registry.list_nodes()

    return MossFleetRegistry


class FleetRuntime:
    def __init__(self, config: FleetConfig | None = None):
        self.config = config or FleetConfig.from_env()
        self.local_registry = NodeRegistry(self.config.ttl_seconds)
        self.ray = None
        self.actor = None
        self.lease_id = ""
        self.error = ""
        self.heartbeat_task: asyncio.Task | None = None

    @property
    def enabled(self) -> bool:
        return self.config.mode != "standalone"

    @property
    def is_controller(self) -> bool:
        return self.config.mode == "controller"

    def local_record(self, include_gpu: bool = True) -> dict[str, Any]:
        probe = probe_local_node(include_gpu=include_gpu)
        return {
            "node_id": self.config.node_id,
            "name": self.config.node_name,
            "base_url": self.config.advertise_url,
            "mode": self.config.mode,
            "hostname": probe.get("hostname"),
            "ip": probe.get("ip"),
            "capabilities": ["worker-api", "agent-bridge", "sessions", "tmux", "files", "websocket"],
            "harnesses": default_registry.capabilities(),
            "metrics": probe,
            "version": "0.1.0",
        }

    def _connect_ray(self) -> None:
        import ray

        if not ray.is_initialized():
            ray.init(
                address=self.config.ray_address,
                namespace=self.config.namespace,
                ignore_reinit_error=True,
                logging_level="ERROR",
            )
        self.ray = ray
        try:
            self.actor = ray.get_actor(self.config.registry_name, namespace=self.config.namespace)
        except ValueError:
            if not self.is_controller:
                raise RuntimeError("MOSS fleet registry does not exist; start the controller first")
            actor_cls = _ray_registry_class(ray)
            self.actor = actor_cls.options(
                name=self.config.registry_name,
                namespace=self.config.namespace,
                lifetime="detached",
                get_if_exists=True,
            ).remote(self.config.ttl_seconds)

    def start_sync(self) -> None:
        local_lease = self.local_registry.register(self.local_record())
        self.lease_id = local_lease["lease_id"]
        if not self.enabled:
            return
        try:
            self._connect_ray()
            lease = self.ray.get(self.actor.register.remote(self.local_record()), timeout=10)
            self.lease_id = lease["lease_id"]
            self.error = ""
        except Exception as exc:
            self.error = f"Ray control plane unavailable: {exc}"

    def heartbeat_sync(self) -> bool:
        patch = {"metrics": probe_local_node(), "harnesses": default_registry.capabilities()}
        if self.actor is not None and self.ray is not None:
            try:
                ok = bool(self.ray.get(
                    self.actor.heartbeat.remote(self.config.node_id, self.lease_id, patch),
                    timeout=10,
                ))
                if ok:
                    self.error = ""
                    return True
            except Exception as exc:
                self.error = f"Ray heartbeat failed: {exc}"
            try:
                self._connect_ray()
                lease = self.ray.get(self.actor.register.remote(self.local_record()), timeout=10)
                self.lease_id = lease["lease_id"]
                return True
            except Exception as exc:
                self.error = f"Ray re-registration failed: {exc}"
                return False
        self.local_registry.heartbeat(self.config.node_id, self.lease_id, patch)
        return not self.enabled

    def _static_nodes(self) -> list[dict[str, Any]]:
        raw = os.environ.get("MOSS_FLEET_STATIC_NODES", "").strip()
        if not raw:
            return []
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            return []
        result = []
        for item in items if isinstance(items, list) else []:
            try:
                result.append({
                    "node_id": str(item["node_id"]),
                    "name": str(item.get("name") or item["node_id"]),
                    "base_url": validate_base_url(str(item["base_url"])),
                    "status": "online",
                    "mode": "worker",
                    "capabilities": item.get("capabilities") or ["worker-api", "sessions", "websocket"],
                    "harnesses": item.get("harnesses") or {},
                    "heartbeat_age_seconds": 0.0,
                })
            except (KeyError, ValueError):
                continue
        return result

    def list_nodes_sync(self) -> list[dict[str, Any]]:
        nodes = self.local_registry.list_nodes()
        if self.actor is not None and self.ray is not None:
            try:
                nodes = self.ray.get(self.actor.list_nodes.remote(), timeout=10)
                self.error = ""
            except Exception as exc:
                self.error = f"Ray registry read failed: {exc}"
        by_id = {node["node_id"]: node for node in nodes}
        for node in self._static_nodes():
            by_id[node["node_id"]] = node
        return sorted(by_id.values(), key=lambda item: (item.get("status") != "online", item.get("name") or item["node_id"]))

    async def heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.heartbeat_seconds)
            await asyncio.to_thread(self.heartbeat_sync)

    async def start(self) -> None:
        await asyncio.to_thread(self.start_sync)
        if self.enabled:
            self.heartbeat_task = asyncio.create_task(self.heartbeat_loop())

    async def stop(self) -> None:
        if self.heartbeat_task:
            self.heartbeat_task.cancel()
            try:
                await self.heartbeat_task
            except asyncio.CancelledError:
                pass

    async def list_nodes(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_nodes_sync)

    async def get_node(self, node_id: str) -> dict[str, Any] | None:
        return next((node for node in await self.list_nodes() if node.get("node_id") == node_id), None)

    def status(self) -> dict[str, Any]:
        return {
            "mode": self.config.mode,
            "enabled": self.enabled,
            "node_id": self.config.node_id,
            "node_name": self.config.node_name,
            "advertise_url": self.config.advertise_url,
            "ray_address": self.config.ray_address if self.enabled else None,
            "ray_connected": self.actor is not None,
            "error": self.error or None,
        }


fleet_runtime = FleetRuntime()
