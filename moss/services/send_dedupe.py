"""Process-local idempotency guard shared by HTTP and WebSocket chat sends."""

import hashlib
import os
import threading
import time

_TTL_SECONDS = float(os.environ.get("MOSS_SEND_DEDUPE_TTL_SECONDS", "8"))
_MAX_ENTRIES = int(os.environ.get("MOSS_SEND_DEDUPE_MAX", "512"))
_LOCK = threading.Lock()
_ENTRIES: dict[str, tuple[float, dict | None]] = {}


def keys(user_id: str, session_id: str, harness: str, message: str,
         client_message_id: str = "") -> list[str]:
    digest = hashlib.sha256((message or "").strip().encode("utf-8")).hexdigest()

    def make(message_id: str) -> str:
        raw = "\0".join([
            user_id or "", session_id or "", (harness or "").lower(), message_id, digest,
        ])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    return list(dict.fromkeys([make(client_message_id or ""), make("")]))


def claim(dedupe_keys: list[str]) -> tuple[bool, dict | None]:
    """Atomically reserve a logical send before any transport delivers it."""
    now = time.monotonic()
    with _LOCK:
        expired = [key for key, (timestamp, _) in _ENTRIES.items() if now - timestamp > _TTL_SECONDS]
        for key in expired:
            _ENTRIES.pop(key, None)
        for key in dedupe_keys:
            item = _ENTRIES.get(key)
            if item:
                result = item[1] or {"success": True, "status": "queued"}
                return False, {**result, "deduped": True}
        # Never evict an in-flight reservation: that would let a concurrent
        # duplicate through. Completed entries are best-effort cache records;
        # active entries may temporarily exceed the soft limit under a burst.
        while len(_ENTRIES) + len(dedupe_keys) > _MAX_ENTRIES:
            completed = [key for key, (_, result) in _ENTRIES.items() if result is not None]
            if not completed:
                break
            oldest = min(completed, key=lambda key: _ENTRIES[key][0])
            _ENTRIES.pop(oldest, None)
        for key in dedupe_keys:
            _ENTRIES[key] = (now, None)
    return True, None


def complete(dedupe_keys: list[str], result: dict) -> None:
    now = time.monotonic()
    with _LOCK:
        for key in dedupe_keys:
            _ENTRIES[key] = (now, dict(result))


def release(dedupe_keys: list[str]) -> None:
    with _LOCK:
        for key in dedupe_keys:
            _ENTRIES.pop(key, None)
