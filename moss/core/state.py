"""Centralized mutable state for the MOSS process."""

import asyncio
import logging
import re
import subprocess
import time
import threading
from collections import OrderedDict
from concurrent.futures import Future

log = logging.getLogger("moss.state")

# ── Background tasks (prevent GC) ────────────────────────────────────────────
background_tasks: set[asyncio.Task] = set()
main_event_loop: asyncio.AbstractEventLoop | None = None

# ── Error patterns for tmux pane detection ────────────────────────────────────
PANE_ERROR_PATTERNS = [
    (re.compile(r'rate.limit', re.I), 'Rate limit — Claude is being throttled. Will retry automatically.'),
    (re.compile(r'\b429\b'), 'Rate limit (429) — too many requests. Will retry automatically.'),
    (re.compile(r'overloaded', re.I), 'API overloaded — servers are busy. Will retry automatically.'),
    (re.compile(r'\b503\b'), 'Service unavailable (503) — will retry automatically.'),
    (re.compile(r'\b403\b'), 'Forbidden (403) — authentication or permission issue.'),
    (re.compile(r'exceed.*(?:token|request)', re.I), 'Rate limit exceeded — will retry automatically.'),
    (re.compile(r'try again later', re.I), 'API throttled — will retry automatically.'),
    (re.compile(r'network.*error|connection.*(?:reset|refused|timeout)', re.I), 'Network error — connection issue.'),
    (re.compile(r'ETIMEDOUT|ECONNRESET|ECONNREFUSED', re.I), 'Network error — connection failed.'),
]

RECOVERABLE_ERROR_PATTERNS = [
    re.compile(r'\b403\b'),
    re.compile(r'\b429\b'),
    re.compile(r'\b503\b'),
    re.compile(r'overloaded', re.I),
    re.compile(r'rate.limit', re.I),
    re.compile(r'network.*error|connection.*(?:reset|refused|timeout)', re.I),
    re.compile(r'ETIMEDOUT|ECONNRESET|ECONNREFUSED'),
    re.compile(r'Please run /login'),
]

IMMEDIATE_RECOVERY_PATTERNS = [
    re.compile(r'Please run /login'),
    re.compile(r'\b403\b'),
]

# ── Queue tracker ─────────────────────────────────────────────────────────────
queue_tracker: dict[str, dict] = {}


def tracker_set_active(session_id: str, message: str | None, cwd_short: str = ""):
    if session_id not in queue_tracker:
        queue_tracker[session_id] = {"active": None, "queued": [], "startedAt": None, "cwdShort": cwd_short}
    t = queue_tracker[session_id]
    t["active"] = message[:200] if message else None
    t["startedAt"] = time.time() if message else None
    if cwd_short:
        t["cwdShort"] = cwd_short
    if not t["active"] and not t["queued"]:
        queue_tracker.pop(session_id, None)


def tracker_set_queued(session_id: str, queued: list[str], cwd_short: str = ""):
    if session_id not in queue_tracker:
        queue_tracker[session_id] = {"active": None, "queued": [], "startedAt": None, "cwdShort": cwd_short}
    queue_tracker[session_id]["queued"] = [m[:200] for m in queued]
    if cwd_short:
        queue_tracker[session_id]["cwdShort"] = cwd_short
    t = queue_tracker[session_id]
    if not t["active"] and not t["queued"]:
        queue_tracker.pop(session_id, None)


# ── Tmux message queue ────────────────────────────────────────────────────────
tmux_queues: dict[str, list[dict]] = {}
tmux_active: dict[str, dict | None] = {}
tmux_processors: dict[str, asyncio.Task | Future] = {}
tmux_msg_counter = 0
tmux_processors_lock = threading.Lock()


def set_main_event_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Register the FastAPI event loop for thread-safe background scheduling."""
    global main_event_loop
    main_event_loop = loop


def tmux_queue_add(session_id: str, message: str, cwd_short: str = "") -> dict:
    global tmux_msg_counter
    tmux_msg_counter += 1
    entry = {"message": message, "id": tmux_msg_counter}
    if session_id not in tmux_queues:
        tmux_queues[session_id] = []
    tmux_queues[session_id].append(entry)
    tracker_set_queued(session_id, [e["message"] for e in tmux_queues[session_id]], cwd_short)
    return entry


def tmux_queue_remove(session_id: str, msg_id: int) -> bool:
    if session_id not in tmux_queues:
        return False
    before = len(tmux_queues[session_id])
    tmux_queues[session_id] = [e for e in tmux_queues[session_id] if e["id"] != msg_id]
    removed = len(tmux_queues[session_id]) < before
    if removed:
        tracker_set_queued(session_id, [e["message"] for e in tmux_queues[session_id]])
    return removed


def tmux_queue_clear(session_id: str) -> int:
    if session_id not in tmux_queues:
        return 0
    count = len(tmux_queues[session_id])
    tmux_queues[session_id] = []
    tracker_set_queued(session_id, [])
    return count


def tmux_queue_get_status(session_id: str) -> dict:
    active = tmux_active.get(session_id)
    queued = tmux_queues.get(session_id, [])
    return {
        "active": {
            "message": active["message"],
            "id": active["id"],
            "elapsed": round(time.time() - active["startedAt"]),
        } if active else None,
        "queued": [{"message": e["message"][:200], "id": e["id"]} for e in queued],
    }


async def tmux_process_loop(session_id: str, cwd_short: str, check_idle_fn, send_input_fn):
    """Background: process tmux queue one message at a time."""
    log.info("tmux_queue: processor started for %s", session_id[:8])
    try:
        while True:
            while not tmux_queues.get(session_id):
                await asyncio.sleep(0.3)
            entry = tmux_queues[session_id].pop(0)
            message = entry["message"]
            tmux_active[session_id] = {"message": message, "id": entry["id"], "startedAt": time.time()}
            tracker_set_active(session_id, message, cwd_short)
            tracker_set_queued(session_id, [e["message"] for e in tmux_queues.get(session_id, [])])

            # A TUI queues input while it is busy — exactly like typing into the
            # terminal — so do NOT block on the previous turn finishing before
            # sending the next message. The old code waited up to 60s for idle
            # before each send and then up to 600s for the whole turn to finish,
            # which serialized a burst into one-at-a-time delivery and added
            # seconds of lag. Send promptly; a small settle + gap keeps a burst
            # in order without the next paste racing this one's Enter.
            await asyncio.sleep(0.3)
            result = await asyncio.to_thread(send_input_fn, session_id, message)
            if not result.get("success"):
                log.warning("tmux_queue: send failed for %s: %s", session_id[:8], result.get("message"))
                tmux_active[session_id] = None
                tracker_set_active(session_id, None)
                continue

            await asyncio.sleep(0.5)
            tmux_active[session_id] = None
            tracker_set_active(session_id, None)
            tracker_set_queued(session_id, [e["message"] for e in tmux_queues.get(session_id, [])])
            log.info("tmux_queue: sent for %s", session_id[:8])
    except asyncio.CancelledError:
        pass
    except Exception as e:
        log.error("tmux_queue: processor for %s crashed: %s", session_id[:8], e)
    finally:
        tmux_active.pop(session_id, None)
        tmux_processors.pop(session_id, None)
        tracker_set_active(session_id, None)


def ensure_tmux_processor(session_id: str, cwd_short: str, check_idle_fn, send_input_fn):
    with tmux_processors_lock:
        task = tmux_processors.get(session_id)
        if task and not task.done():
            return

        coro = tmux_process_loop(session_id, cwd_short, check_idle_fn, send_input_fn)
        try:
            loop = asyncio.get_running_loop()
            tmux_processors[session_id] = loop.create_task(coro)
            return
        except RuntimeError:
            pass

        loop = main_event_loop
        if loop and loop.is_running():
            tmux_processors[session_id] = asyncio.run_coroutine_threadsafe(coro, loop)
            return

        coro.close()
        raise RuntimeError("No running event loop for tmux queue processor")


# ── Activity monitor state ────────────────────────────────────────────────────
global_activity: dict[str, str] = {}
# Why a "waiting" session waits: the matched prompt kind (permission, choice, ...).
global_activity_waiting_kind: dict[str, str] = {}
# Human-readable detail for a busy session (e.g. "2 background tasks running").
global_activity_detail: dict[str, str] = {}
# ISO timestamp when the current busy state began.
global_activity_started_at: dict[str, str] = {}
# Live background/subagent counts per activity key.
global_activity_bg: dict[str, dict[str, int]] = {}
global_activity_completions: list[dict] = []
global_activity_lock = asyncio.Lock()

# ── TTS pool state ────────────────────────────────────────────────────────────
tts_pool_index = 0
tts_pool_lock = threading.Lock()
tts_pool_cache: list[str] = []
tts_pool_cache_time: float = 0


# ── BoundedUUIDSet ────────────────────────────────────────────────────────────
class BoundedUUIDSet:
    """Set with LRU eviction."""

    def __init__(self, maxsize: int = 10000):
        self._data: OrderedDict[str, None] = OrderedDict()
        self._maxsize = maxsize

    def add(self, item: str) -> None:
        if item in self._data:
            self._data.move_to_end(item)
        else:
            self._data[item] = None
            if len(self._data) > self._maxsize:
                self._data.popitem(last=False)

    def __contains__(self, item: str) -> bool:
        return item in self._data


def check_pane_error(session_id: str, find_pane_fn) -> str | None:
    """Check if a tmux pane shows an API error in the LAST few lines only."""
    pane, _ = find_pane_fn(session_id)
    if not pane:
        return None
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", pane, "-p", "-S", "-5"],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode != 0:
            return None
        content = result.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    # Only match if error is AFTER the last prompt (not in scroll history)
    last_prompt = content.rfind('❯')
    for pattern, message in PANE_ERROR_PATTERNS:
        match = pattern.search(content)
        if match:
            if last_prompt >= 0 and match.start() < last_prompt:
                continue  # Error is in history, not current
            return message
    return None
