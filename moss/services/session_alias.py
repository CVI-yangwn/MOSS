"""Resolve a Claude session id that was continued into a newer transcript.

Claude Code can move a live conversation into a new transcript file and leaves a
``continued-in`` record at the end of the old one. Anything that still holds the
old id (a saved link, an open tab, a tmux pane binding) must reach the live
successor, otherwise it asks for a session the index no longer knows.

The transcripts are the source of truth, so this reads them directly instead of
relying on what discovery last saw: it survives restarts, covers chains
(A -> B -> C) and does not care which id the process registry names.
"""

from __future__ import annotations

import glob
import os
import threading
import time

from ..paths import get_projects_dirs
from ..sessions.claude_discovery import _continued_in_target
from ..sessions.ids import _validate_session_id

MAX_HOPS = 8
_HIT_TTL = 10.0      # a successor can itself continue, so re-check soon
_MISS_TTL = 30.0     # most ids never continued; avoid re-reading their transcript
_CACHE_MAX = 2000
_cache: dict[str, tuple[float, str | None]] = {}
_lock = threading.Lock()


def _transcript(session_id: str) -> str | None:
    """Path of ``<id>.jsonl`` under any projects dir (one directory level, no deep walk)."""
    for projects in get_projects_dirs():
        hits = glob.glob(os.path.join(glob.escape(projects), "*", f"{session_id}.jsonl"))
        if hits:
            return hits[0]
    return None


def resolve_continuation(session_id: str) -> str | None:
    """Live successor of ``session_id`` across ``continued-in`` hops, or None."""
    if not _validate_session_id(session_id):
        return None
    now = time.time()
    with _lock:
        hit = _cache.get(session_id)
        if hit and now - hit[0] < (_HIT_TTL if hit[1] else _MISS_TTL):
            return hit[1]
    current, seen = session_id, {session_id}
    for _ in range(MAX_HOPS):
        path = _transcript(current)
        target = _continued_in_target(path) if path else None
        if not target or target in seen or not _transcript(target):
            break
        seen.add(target)
        current = target
    result = current if current != session_id else None
    with _lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[session_id] = (now, result)
    return result


def clear_cache() -> None:
    with _lock:
        _cache.clear()
