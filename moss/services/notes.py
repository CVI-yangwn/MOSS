"""Per-user personal sticky notes (global + per-session) with atomic persistence."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

from ..auth import CurrentUser

NOTES_DIR = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "notes")

_LOCK = threading.RLock()
_MAX_CONTENT_CHARS = 100_000
_MAX_LINKS = 100
_MAX_SESSIONS = 500


def _safe_user_key(user: CurrentUser) -> str:
    raw = str(getattr(user, "user_id", "") or "shared")
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw).strip("._")
    return safe or "shared"


def _user_notes_path(user: CurrentUser) -> str:
    return os.path.join(NOTES_DIR, f"{_safe_user_key(user)}.json")


def _default_doc() -> dict[str, Any]:
    return {
        "global": {"content": "", "links": [], "updatedAt": 0},
        "sessions": {},
    }


def _normalize_links(raw_links: Any) -> list[dict[str, str]]:
    if not isinstance(raw_links, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_links[:_MAX_LINKS]:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()[:240]
        session_id = str(item.get("sessionId") or "").strip()[:200]
        tmux_session = str(item.get("tmuxSession") or "").strip()[:200]
        harness = str(item.get("harness") or "").strip()[:40]
        cwd_short = str(item.get("cwdShort") or "").strip()[:120]
        fleet_node_id = str(item.get("fleetNodeId") or "").strip()[:120]
        label = str(item.get("label") or cwd_short or tmux_session or session_id[:8] or "session").strip()[:120]
        dedup_key = key or f"{harness}:{session_id or tmux_session}"
        if not dedup_key or dedup_key in seen:
            continue
        seen.add(dedup_key)
        entry = {
            "key": dedup_key,
            "sessionId": session_id,
            "harness": harness,
            "tmuxSession": tmux_session,
            "cwdShort": cwd_short,
            "label": label,
        }
        if fleet_node_id:
            entry["fleetNodeId"] = fleet_node_id
        out.append(entry)
    return out


def _normalize_entry(raw: Any, *, include_label: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        entry: dict[str, Any] = {"content": "", "links": [], "updatedAt": 0}
        if include_label:
            entry["label"] = ""
        return entry
    content = str(raw.get("content") or "")[:_MAX_CONTENT_CHARS]
    links = _normalize_links(raw.get("links"))
    try:
        updated_at = int(raw.get("updatedAt") or 0)
    except (TypeError, ValueError):
        updated_at = 0
    entry = {"content": content, "links": links, "updatedAt": updated_at}
    if include_label:
        entry["label"] = str(raw.get("label") or "").strip()[:160]
    return entry


def _load_doc(user: CurrentUser) -> dict[str, Any]:
    path = _user_notes_path(user)
    if not os.path.isfile(path):
        return _default_doc()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:  # noqa: BLE001
        return _default_doc()
    if not isinstance(raw, dict):
        return _default_doc()
    sessions_raw = raw.get("sessions")
    sessions: dict[str, dict[str, Any]] = {}
    if isinstance(sessions_raw, dict):
        for k, v in sessions_raw.items():
            sk = str(k or "").strip()[:240]
            if not sk:
                continue
            entry = _normalize_entry(v, include_label=True)
            if entry["content"].strip() or entry["links"]:
                sessions[sk] = entry
    return {
        "global": _normalize_entry(raw.get("global"), include_label=False),
        "sessions": sessions,
    }


def _save_doc(user: CurrentUser, doc: dict[str, Any]) -> None:
    os.makedirs(NOTES_DIR, exist_ok=True)
    path = _user_notes_path(user)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def get_user_notes(user: CurrentUser) -> dict[str, Any]:
    with _LOCK:
        return _load_doc(user)


def update_user_note(
    user: CurrentUser,
    *,
    scope: str,
    content: str = "",
    links: list[dict[str, Any]] | None = None,
    session_key: str = "",
    label: str = "",
) -> dict[str, Any]:
    clean_scope = str(scope or "").strip().lower()
    if clean_scope not in {"global", "session"}:
        raise ValueError("scope must be 'global' or 'session'")
    clean_content = str(content or "")[:_MAX_CONTENT_CHARS]
    clean_links = _normalize_links(links)
    now = int(time.time())

    with _LOCK:
        doc = _load_doc(user)
        if clean_scope == "global":
            doc["global"] = {
                "content": clean_content,
                "links": clean_links,
                "updatedAt": now,
            }
        else:
            sk = str(session_key or "").strip()[:240]
            if not sk:
                raise ValueError("sessionKey is required when scope is 'session'")
            if not clean_content.strip() and not clean_links:
                doc["sessions"].pop(sk, None)
            else:
                doc["sessions"][sk] = {
                    "content": clean_content,
                    "links": clean_links,
                    "label": str(label or "").strip()[:160],
                    "updatedAt": now,
                }
                if len(doc["sessions"]) > _MAX_SESSIONS:
                    ordered = sorted(
                        doc["sessions"].items(),
                        key=lambda kv: int(kv[1].get("updatedAt") or 0),
                        reverse=True,
                    )
                    doc["sessions"] = dict(ordered[:_MAX_SESSIONS])
        _save_doc(user, doc)
        return doc
