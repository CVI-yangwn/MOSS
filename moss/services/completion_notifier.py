"""Single choke point for "a session finished" notifications.

Design follows how mature notification systems (Slack, APNs/FCM, GitHub) and the
agent CLIs themselves handle this:

* **Authoritative signal over inference.**  Claude Code and Codex fire a
  lifecycle ``Stop`` hook exactly once per finished turn and tell us the session
  id and the tmux pane.  That is the primary source ("hook").  Scraping the
  terminal to guess that a turn ended ("poll") is only a fallback for sessions
  that have no hook (agy, hermes, pi, or a CLI started before the hook was
  installed).
* **Once a session is known to emit hooks, polling never notifies for it.**  A
  redraw, a dismissed prompt or a restart can fake an idle edge on the screen;
  the hook cannot.
* **Idempotency key + collapse window.**  The same turn is never announced
  twice (explicit turn key), and two different sources reporting the same
  session within a short window collapse into one notification.
* **Identity travels with the event** (project, tmux window, pane), so a
  notification can always say *which* window finished.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict

from ..core.state import global_activity_completions, global_activity_lock
from ..event_bus import event_bus

logger = logging.getLogger(__name__)

SOURCE_HOOK = "hook"
SOURCE_POLL = "poll"

# Two different sources reporting the same session inside this window are one
# notification (the hook arrives first, the poller sees the same edge a tick later).
CROSS_SOURCE_WINDOW_SECONDS = 12.0
# A session that has emitted a lifecycle hook is trusted to keep doing so.
HOOK_SEEN_TTL_SECONDS = 14 * 86400
_MAX_TURN_KEYS = 4000
_MAX_COMPLETIONS = 20
_PERSIST_EVERY_SECONDS = 3600

_LOCK = threading.Lock()
_hook_seen: dict[str, float] = {}
_recent: dict[str, tuple[float, str]] = {}  # session key -> (ts, source)
_turn_keys: "OrderedDict[str, float]" = OrderedDict()
_loaded = False


def _state_path() -> str:
    home = os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))
    return os.path.join(home, "lifecycle_hook_seen.json")


def session_key(harness: str, session_id: str) -> str:
    return f"{str(harness or 'claude').lower()}:{session_id}"


def _load() -> None:
    global _loaded
    if _loaded:
        return
    _loaded = True
    try:
        with open(_state_path(), encoding="utf-8") as handle:
            data = json.load(handle)
        now = time.time()
        for key, ts in (data or {}).items():
            if isinstance(ts, (int, float)) and now - ts < HOOK_SEEN_TTL_SECONDS:
                _hook_seen[str(key)] = float(ts)
    except (OSError, ValueError):
        pass


def _persist() -> None:
    path = _state_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(_hook_seen, handle)
        os.replace(tmp, path)
    except OSError:
        logger.debug("could not persist lifecycle hook state", exc_info=True)


def note_hook_seen(harness: str, session_id: str) -> None:
    """Record that this session delivers lifecycle hooks (so polling stands down)."""
    if not session_id:
        return
    key = session_key(harness, session_id)
    now = time.time()
    with _LOCK:
        _load()
        previous = _hook_seen.get(key)
        _hook_seen[key] = now
        if len(_hook_seen) > 5000:
            for stale in sorted(_hook_seen, key=_hook_seen.get)[: len(_hook_seen) - 4000]:
                _hook_seen.pop(stale, None)
        # Persist when a session is first seen, then at most hourly.
        if previous is None or now - previous > _PERSIST_EVERY_SECONDS:
            _persist()


def hook_capable(harness: str, session_id: str) -> bool:
    if not session_id:
        return False
    with _LOCK:
        _load()
        ts = _hook_seen.get(session_key(harness, session_id))
    return bool(ts and time.time() - ts < HOOK_SEEN_TTL_SECONDS)


def reset_for_tests() -> None:
    global _loaded
    with _LOCK:
        _hook_seen.clear()
        _recent.clear()
        _turn_keys.clear()
        _loaded = True


def _admit(event: dict, source: str, turn_key: str) -> bool:
    harness = str(event.get("harness") or "claude")
    sid = str(event.get("localSessionId") or event.get("sessionId") or "")
    key = session_key(harness, sid)
    now = time.time()
    with _LOCK:
        _load()
        if source == SOURCE_POLL:
            ts = _hook_seen.get(key)
            if ts and now - ts < HOOK_SEEN_TTL_SECONDS:
                logger.info("completion skipped (session is hook-driven): key=%s", key)
                return False
        if turn_key:
            tkey = f"{key}|{turn_key}"
            if tkey in _turn_keys:
                logger.info("completion skipped (turn already announced): key=%s", key)
                return False
        previous = _recent.get(key)
        if previous and previous[1] != source and now - previous[0] < CROSS_SOURCE_WINDOW_SECONDS:
            logger.info("completion collapsed (%s after %s): key=%s", source, previous[1], key)
            return False
        if turn_key:
            _turn_keys[tkey] = now
            while len(_turn_keys) > _MAX_TURN_KEYS:
                _turn_keys.popitem(last=False)
        _recent[key] = (now, source)
        if len(_recent) > 5000:
            _recent.clear()
    return True


async def publish_completion(event: dict, *, source: str, turn_key: str = "") -> dict | None:
    """Publish ``session.completed`` once; returns the bus record or None when dropped."""
    if not _admit(event, source, turn_key):
        return None
    published = await event_bus.publish(event)
    harness = published.get("harness") or event.get("harness")
    sid = event.get("sessionId")
    async with global_activity_lock:
        global_activity_completions.append({
            "sessionId": sid,
            "localSessionId": event.get("localSessionId") or sid,
            "activityKey": f"{harness}:{sid}",
            "cwdShort": event.get("cwdShort", ""),
            "tmuxSession": event.get("tmuxSession", ""),
            "tmuxWindowName": event.get("tmuxWindowName", ""),
            "sessionName": event.get("sessionName", ""),
            "timestamp": published["timestamp"],
            "eventId": published["id"],
            "type": published["type"],
            "harness": harness,
            "globalSessionId": published.get("globalSessionId"),
            "fleetNodeId": published.get("fleetNodeId"),
            "ownerUserId": published.get("ownerUserId"),
            "ownerUsername": published.get("ownerUsername"),
            "source": source,
        })
        if len(global_activity_completions) > _MAX_COMPLETIONS:
            global_activity_completions[:] = global_activity_completions[-_MAX_COMPLETIONS:]
    logger.info(
        "completion published: source=%s key=%s window=%s",
        source, session_key(str(harness), str(event.get("localSessionId") or sid)),
        event.get("tmuxWindowName") or event.get("tmuxSession"),
    )
    return published
