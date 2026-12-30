"""Persistent multi-master MOSS peer registry."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from ..fleet import fleet_runtime, validate_base_url

CLUSTER_DIR = Path(os.environ.get("MOSS_CLUSTER_DIR", os.path.expanduser("~/.moss")))
PEERS_PATH = Path(os.environ.get("MOSS_CLUSTER_PEERS_PATH", CLUSTER_DIR / "cluster_peers.json"))


def _now() -> float:
    return time.time()


def _read_peers() -> dict[str, dict[str, Any]]:
    data = _read_store()
    peers = data.get("peers") if isinstance(data.get("peers"), dict) else data
    result = {}
    for node_id, record in peers.items():
        if isinstance(record, dict) and record.get("node_id") and record.get("base_url"):
            result[str(node_id)] = dict(record)
    return result


def _read_store() -> dict[str, Any]:
    try:
        with open(PEERS_PATH) as f:
            data = json.load(f)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def _write_store(store: dict[str, Any]) -> None:
    PEERS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PEERS_PATH.with_suffix(PEERS_PATH.suffix + ".tmp")
    with open(tmp, "w") as f:
        json.dump(store, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, PEERS_PATH)


def _write_peers(peers: dict[str, dict[str, Any]]) -> None:
    store = _read_store()
    store["peers"] = peers
    _write_store(store)


def _node_aliases() -> dict[str, str]:
    aliases = _read_store().get("node_aliases") or {}
    return {str(k): str(v) for k, v in aliases.items() if str(v).strip()} if isinstance(aliases, dict) else {}


def _apply_alias(record: dict[str, Any]) -> dict[str, Any]:
    aliases = _node_aliases()
    alias = aliases.get(str(record.get("node_id") or ""))
    if alias:
        record = dict(record)
        record["display_name"] = alias
        record["name"] = alias
        record["renamed"] = True
    return record


def local_node_record() -> dict[str, Any]:
    record = fleet_runtime.local_record()
    record["status"] = "online"
    record["self"] = True
    return _apply_alias(record)


def set_node_name(node_id: str, name: str) -> dict[str, Any]:
    node_id = str(node_id or "").strip()
    name = str(name or "").strip()
    if not node_id:
        raise ValueError("node_id is required")
    if len(name) > 80:
        raise ValueError("node name must be at most 80 characters")
    store = _read_store()
    aliases = store.get("node_aliases") if isinstance(store.get("node_aliases"), dict) else {}
    if name:
        aliases[node_id] = name
    else:
        aliases.pop(node_id, None)
    store["node_aliases"] = aliases
    peers = _read_peers()
    if node_id in peers:
        if name:
            peers[node_id]["name"] = name
            peers[node_id]["display_name"] = name
            peers[node_id]["renamed"] = True
        else:
            peers[node_id].pop("display_name", None)
            peers[node_id].pop("renamed", None)
        store["peers"] = peers
    _write_store(store)
    if node_id == fleet_runtime.config.node_id:
        return local_node_record()
    peer = peers.get(node_id)
    if not peer:
        raise ValueError("cluster node not found")
    return _apply_alias(peer)


def normalize_peer(record: dict[str, Any]) -> dict[str, Any]:
    node_id = str(record.get("node_id") or record.get("nodeId") or "").strip()
    if not node_id:
        raise ValueError("node_id is required")
    if node_id == fleet_runtime.config.node_id:
        raise ValueError("cannot add this MOSS node as its own peer")
    base_url = validate_base_url(str(record.get("base_url") or record.get("baseUrl") or ""))
    now = _now()
    return {
        "node_id": node_id,
        "name": str(record.get("name") or record.get("node_name") or record.get("nodeName") or node_id),
        "base_url": base_url,
        "status": str(record.get("status") or "online"),
        "mode": str(record.get("mode") or "peer"),
        "capabilities": record.get("capabilities") or ["worker-api", "agent-bridge", "sessions", "websocket"],
        "harnesses": record.get("harnesses") or {},
        "metrics": record.get("metrics") or {},
        "hostname": record.get("hostname"),
        "ip": record.get("ip"),
        "version": record.get("version"),
        "joined_at": float(record.get("joined_at") or now),
        "last_seen": float(record.get("last_seen") or now),
    }


def upsert_peer(record: dict[str, Any]) -> dict[str, Any]:
    peer = normalize_peer(record)
    aliases = _node_aliases()
    if aliases.get(peer["node_id"]):
        peer["display_name"] = aliases[peer["node_id"]]
        peer["name"] = aliases[peer["node_id"]]
        peer["renamed"] = True
    peers = _read_peers()
    previous = peers.get(peer["node_id"]) or {}
    peer["joined_at"] = float(previous.get("joined_at") or peer["joined_at"])
    peer["last_seen"] = _now()
    peers[peer["node_id"]] = peer
    _write_peers(peers)
    return peer


def remove_peer(node_id: str) -> bool:
    peers = _read_peers()
    existed = node_id in peers
    if existed:
        peers.pop(node_id, None)
        _write_peers(peers)
    return existed


def list_peers(include_self: bool = True) -> list[dict[str, Any]]:
    peers = [_apply_alias(peer) for peer in _read_peers().values()]
    peers.sort(key=lambda item: item.get("name") or item["node_id"])
    if include_self:
        return [local_node_record(), *peers]
    return peers


def get_peer(node_id: str) -> dict[str, Any] | None:
    if node_id in {"local", fleet_runtime.config.node_id}:
        return local_node_record()
    peer = _read_peers().get(node_id)
    return _apply_alias(peer) if peer else None


def import_peers(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    imported = []
    for record in records:
        try:
            if str(record.get("node_id") or record.get("nodeId") or "") == fleet_runtime.config.node_id:
                continue
            imported.append(upsert_peer(record))
        except ValueError:
            continue
    return imported
