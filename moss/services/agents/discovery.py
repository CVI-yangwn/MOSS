"""Cached agent session discovery, lookup and attention state."""

from __future__ import annotations

import contextvars
import json
import logging
import os
import threading
import time

from ...agent_bridge import default_registry
from ...auth import CurrentUser
from ...ownership import can_read_session, filter_owned


log = logging.getLogger("moss.services.agent_sessions")

_DISCOVERY_CACHE_TTL = float(os.environ.get("MOSS_AGENT_DISCOVERY_CACHE_TTL", "8"))
_DISCOVERY_INITIAL_WAIT_SECONDS = float(os.environ.get("MOSS_AGENT_DISCOVERY_INITIAL_WAIT_SECONDS", "1.5"))
_DISCOVERY_CACHE_LOCK = threading.Lock()
_DISCOVERY_CACHE: dict[str, tuple[float, list[dict]]] = {}
_DISCOVERY_REFRESHING: set[str] = set()
_DISCOVERY_EVENTS: dict[str, threading.Event] = {}
_DISCOVERY_HOOK_STAMPS: dict[str, int | None] = {}
_SESSION_ID_CACHE: dict[tuple[str, str], dict] = {}
_HISTORY_IDENTITY_PATH = os.path.expanduser("~/.moss/history-identities.json")
_HISTORY_IDENTITY_LOCK = threading.Lock()


def _sort_sessions(sessions: list[dict]) -> list[dict]:
    return sorted(
        sessions,
        key=lambda s: str(s.get("lastActivity") or s.get("startedAt") or ""),
        reverse=True,
    )


def _cache_key(harness: str | None) -> str:
    return (harness or "").strip().lower()


def _persist_history_identities(sessions: list[dict]) -> None:
    updates = {}
    for item in sessions:
        harness = str(item.get("harness") or item.get("kind") or "")
        session_id = str(item.get("sessionId") or "")
        path = str(item.get("jsonlPath") or "")
        if harness == "claude" and session_id and not path:
            # Claude discovery has an exact session id + cwd binding but its
            # public card omits jsonlPath. Resolve it once here so a MOSS restart
            # can serve history immediately instead of waiting 10-30s for a
            # fresh shared-host discovery pass.
            from ...sessions.claude_history import get_jsonl_path
            path = get_jsonl_path(session_id, str(item.get("cwd") or "")) or ""
        if harness not in {"claude", "codex"} or not session_id or not path or not os.path.isfile(path):
            continue
        item = {**item, "jsonlPath": path}
        updates[f"{harness}:{session_id}"] = {
            key: item.get(key) for key in (
                "sessionId", "harness", "kind", "cwd", "cwdShort", "jsonlPath",
                "ownerUserId", "ownerUsername", "tmuxSession", "inTmux", "alive",
            ) if item.get(key) is not None
        }
    if not updates:
        return
    with _HISTORY_IDENTITY_LOCK:
        try:
            with open(_HISTORY_IDENTITY_PATH, encoding="utf-8") as source:
                identities = json.load(source)
        except (OSError, json.JSONDecodeError):
            identities = {}
        identities.update(updates)
        try:
            os.makedirs(os.path.dirname(_HISTORY_IDENTITY_PATH), exist_ok=True)
            tmp = _HISTORY_IDENTITY_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as target:
                json.dump(identities, target, indent=2)
                target.write("\n")
            os.replace(tmp, _HISTORY_IDENTITY_PATH)
        except OSError:
            pass


def _persisted_history_identity(session_id: str, harness: str | None) -> dict | None:
    harness = _cache_key(harness)
    if harness not in {"claude", "codex"}:
        return None
    with _HISTORY_IDENTITY_LOCK:
        try:
            with open(_HISTORY_IDENTITY_PATH, encoding="utf-8") as source:
                item = (json.load(source) or {}).get(f"{harness}:{session_id}")
        except (OSError, json.JSONDecodeError):
            return None
    if not isinstance(item, dict) or not os.path.isfile(str(item.get("jsonlPath") or "")):
        return None
    return dict(item)


def _refresh_discovery_cache(key: str, harness: str | None, done: threading.Event | None = None) -> None:
    try:
        started = time.monotonic()
        hook_stamp = _session_hook_stamp(harness)
        sessions = default_registry.discover_sessions(harness)
        elapsed = time.monotonic() - started
        with _DISCOVERY_CACHE_LOCK:
            _DISCOVERY_CACHE[key] = (time.monotonic(), [dict(item) for item in sessions])
            _DISCOVERY_HOOK_STAMPS[key] = hook_stamp
            fresh_keys: set[tuple[str, str]] = set()
            for item in sessions:
                sid = str(item.get("sessionId") or "")
                item_harness = str(item.get("harness") or harness or key)
                if sid:
                    _SESSION_ID_CACHE[(item_harness, sid)] = dict(item)
                    fresh_keys.add((item_harness, sid))
            # Evict ids that dropped out of THIS discovery pass so a superseded
            # session (e.g. the pane rotated to a fresh UUID via /new or /clear)
            # can no longer be served from the id cache as a live, pane-bound
            # card. Scope the prune to the harness(es) this refresh covered.
            scope = {k[0] for k in fresh_keys}
            if harness:
                scope.add(_cache_key(harness))
                scope.add(str(harness))
            for stale in [k for k in _SESSION_ID_CACHE if k[0] in scope and k not in fresh_keys]:
                _SESSION_ID_CACHE.pop(stale, None)
        _persist_history_identities(sessions)
        if elapsed > 2:
            log.info("Agent session discovery refreshed key=%s sessions=%d elapsed=%.2fs", key or "all", len(sessions), elapsed)
    except Exception as exc:
        log.warning("Agent session discovery refresh failed key=%s: %s", key or "all", exc)
    finally:
        with _DISCOVERY_CACHE_LOCK:
            _DISCOVERY_REFRESHING.discard(key)
            _DISCOVERY_EVENTS.pop(key, None)
        if done:
            done.set()


def _ensure_discovery_refresh(key: str, harness: str | None, done: threading.Event | None = None) -> bool:
    with _DISCOVERY_CACHE_LOCK:
        if key in _DISCOVERY_REFRESHING:
            if done:
                existing = _DISCOVERY_EVENTS.get(key)
                if existing:
                    threading.Thread(target=lambda: (existing.wait(), done.set()), daemon=True).start()
            return False
        _DISCOVERY_REFRESHING.add(key)
        done = done or threading.Event()
        _DISCOVERY_EVENTS[key] = done
    thread = threading.Thread(target=_refresh_discovery_cache, args=(key, harness, done), daemon=True)
    thread.start()
    return True


def _fast_tmux_fallback(harness: str | None) -> list[dict]:
    """Return live tmux-backed sessions when full discovery is still warming."""
    return []


def _session_hook_stamp(harness: str | None) -> int | None:
    if _cache_key(harness) == "agy":
        from ...agent_bridge.agy import state_root
        try:
            return (state_root() / "panes").stat().st_mtime_ns
        except OSError:
            return None
    if _cache_key(harness) == "hermes":
        from ...agent_bridge.hermes import session_hook_stamp as hermes_stamp
        return hermes_stamp()
    if _cache_key(harness) == 'codex':
        from ...sessions.codex_discovery import discover_codex_sessions

        # Codex allocates its TUI thread reference on /clear and /new, before
        # writing a rollout. This also catches resets typed in a terminal tab.
        stamps = []
        for home in getattr(discover_codex_sessions, '_scanned_homes', []):
            try:
                stamps.append((home, os.stat(os.path.join(home, 'tui-thread-reference-capabilities')).st_mtime_ns))
            except OSError:
                continue
        try:
            marker_dir = os.path.expanduser("~/.moss/session_hooks/codex_panes")
            stamps.append(("pane-hooks", os.stat(marker_dir).st_mtime_ns))
        except OSError:
            pass
        return hash(tuple(stamps)) if stamps else None
    if _cache_key(harness) != "claude":
        return None
    try:
        # SessionStart atomically replaces the pane binding on /clear and /new,
        # changing this directory's mtime without a process or transcript scan.
        return os.stat(os.path.expanduser("~/.moss/session_hooks/panes")).st_mtime_ns
    except OSError:
        return None


def refresh_agent_session_cache(harness: str) -> None:
    """Refresh one harness after a terminal command, sharing in-flight work."""
    key = _cache_key(harness)
    from ...sessions.codex_discovery import discover_codex_sessions
    from ...sessions.claude_discovery import discover_sessions

    discover = {"claude": discover_sessions, "codex": discover_codex_sessions}.get(key)
    with _DISCOVERY_CACHE_LOCK:
        refreshing = key in _DISCOVERY_REFRESHING
    if not refreshing and discover is not None:
        # Codex's underlying snapshot otherwise survives /new for 120 seconds.
        discover._cache_time = 0.0
    done = threading.Event()
    _ensure_discovery_refresh(key, harness, done)
    done.wait(max(0.0, _DISCOVERY_INITIAL_WAIT_SECONDS))


def _discover_sessions_cached(harness: str | None = None) -> list[dict]:
    if harness is None:
        sessions: list[dict] = []
        seen: set[tuple[str, str]] = set()
        for name in default_registry.names():
            for item in _discover_sessions_cached(name):
                key = (str(item.get("harness") or name), str(item.get("sessionId") or ""))
                if key in seen:
                    continue
                seen.add(key)
                sessions.append(item)
        return sessions

    key = _cache_key(harness)
    now = time.monotonic()
    hook_stamp = _session_hook_stamp(harness)
    with _DISCOVERY_CACHE_LOCK:
        cached = _DISCOVERY_CACHE.get(key)
        hook_changed = _DISCOVERY_HOOK_STAMPS.get(key, hook_stamp) != hook_stamp
        if cached:
            age = now - cached[0]
            sessions = [dict(item) for item in cached[1]]
        else:
            age = None
            sessions = []

    if cached and age is not None:
        if hook_changed:
            refresh_agent_session_cache(harness)
            with _DISCOVERY_CACHE_LOCK:
                cached = _DISCOVERY_CACHE.get(key)
                return [dict(item) for item in cached[1]] if cached else sessions
        elif age >= _DISCOVERY_CACHE_TTL:
            _ensure_discovery_refresh(key, harness)
        return sessions

    done = threading.Event()
    started = _ensure_discovery_refresh(key, harness, done)
    if (harness or "").strip().lower() == "codex":
        return _fast_tmux_fallback(harness)
    if started or key in _DISCOVERY_REFRESHING:
        done.wait(max(0.0, _DISCOVERY_INITIAL_WAIT_SECONDS))
    with _DISCOVERY_CACHE_LOCK:
        cached = _DISCOVERY_CACHE.get(key)
        if cached:
            return [dict(item) for item in cached[1]]
    return _fast_tmux_fallback(harness)


def discover_agent_sessions_cached(harness: str | None = None) -> list[dict]:
    """Public, cached discovery for background loops.

    Background monitors run every few seconds; an uncached pass walks every
    tmux pane's process tree, so they must share the same TTL cache the HTTP
    handlers use.
    """
    return _discover_sessions_cached(harness)


def clear_agent_session_cache() -> None:
    with _DISCOVERY_CACHE_LOCK:
        _DISCOVERY_CACHE.clear()
        _SESSION_ID_CACHE.clear()
    # The adapters have short lower-level caches of their own. Lifecycle
    # operations must invalidate those too or an immediate reconnect can see
    # the process that was just replaced and report the session as offline.
    from ...sessions.codex_discovery import discover_codex_sessions
    from ...sessions.claude_discovery import discover_sessions
    from ...sessions.tmux_sessions import list_tmux_sessions

    for discover in (discover_sessions, discover_codex_sessions, list_tmux_sessions):
        for attr in ("_cache", "_cache_by_id", "_cache_time"):
            if hasattr(discover, attr):
                delattr(discover, attr)


def hydrate_persisted_history_identities() -> int:
    """Seed the hot identity cache without running harness discovery.

    Exact bindings were verified when persisted. Loading them is bounded local
    JSON I/O and makes restart recovery immediate even when shared-host process
    discovery takes tens of seconds. Missing transcripts are ignored.
    """
    with _HISTORY_IDENTITY_LOCK:
        try:
            with open(_HISTORY_IDENTITY_PATH, encoding="utf-8") as source:
                identities = json.load(source) or {}
        except (OSError, json.JSONDecodeError):
            return 0
    # GPFS stat can be slow when the persisted index contains many histories.
    # Never hold the global discovery lock while touching the filesystem: every
    # sidebar request needs that lock briefly to read its cache.
    valid: list[tuple[str, str, dict]] = []
    for item in identities.values():
        if not isinstance(item, dict):
            continue
        harness = _cache_key(str(item.get("harness") or item.get("kind") or ""))
        session_id = str(item.get("sessionId") or "")
        path = str(item.get("jsonlPath") or "")
        if harness not in {"claude", "codex"} or not session_id or not os.path.isfile(path):
            continue
        valid.append((harness, session_id, dict(item)))
    with _DISCOVERY_CACHE_LOCK:
        for harness, session_id, item in valid:
            _SESSION_ID_CACHE[(harness, session_id)] = item
    return len(valid)


def warm_agent_session_cache() -> None:
    """Restore exact identities, then enrich them via background discovery."""
    hydrate_persisted_history_identities()
    for harness in ("claude", "codex", "agy", "hermes"):
        key = _cache_key(harness)
        with _DISCOVERY_CACHE_LOCK:
            if key in _DISCOVERY_REFRESHING:
                continue
            _DISCOVERY_REFRESHING.add(key)
        _refresh_discovery_cache(key, harness)


def list_tmux_agent_sessions(user: CurrentUser) -> list[dict]:
    """Resolve readable live window identities independently of personal lists.

    The tmux tree shows host windows. An admin may read a window's chat even
    when its owner is excluded from their personal Sessions view. Applying
    that view's filter here loses the identity and opens a terminal instead.
    """
    return _sort_sessions([
        session for session in _discover_sessions_cached()
        if session.get("alive")
        and (session.get("tmuxSession") or session.get("inTmux"))
        and can_read_session(session, user)
    ])


def list_agent_sessions(user: CurrentUser, include_dead: bool = True, harness: str | None = None) -> list[dict]:
    sessions = _discover_sessions_cached(harness)
    sessions = filter_owned(sessions, user, "agent")
    from ...core.state import global_activity
    for session in sessions:
        sid = str(session.get("sessionId") or "")
        kind = str(session.get("harness") or session.get("kind") or "claude")
        observed = global_activity.get(f"{kind}:{sid}")
        # A stale activity event must never resurrect a history-only session.
        # This was the source of cards whose agent UUID looked "working" even
        # though the tmux pane belonged to a newer Codex UUID.
        if not session.get("alive"):
            session["runtimeStatus"] = "offline"
        elif observed:
            session["runtimeStatus"] = {"busy": "working", "waiting": "waiting", "background": "background"}.get(observed, observed)
        else:
            session["runtimeStatus"] = "unknown"
    # A pane can start a new Codex thread while the old UUID still has stale
    # activity. Never render that old history-only UUID as the live agent next
    # to a different tmux identity — but never treat empty/missing tmuxSession
    # (headless/non-tmux live sessions) as a live pane that hides all offline
    # sessions, and compare at window granularity (`session:window`) rather than
    # collapsing every window in a tmux session together.
    def _tmux_window_key(item: dict) -> str:
        raw = str(item.get("inTmux") or item.get("tmuxSession") or "").strip()
        if not raw:
            return ""
        if ":" in raw:
            sess, win = raw.split(":", 1)
            return f"{sess}:{win.split('.', 1)[0]}"
        return raw

    live_panes = {
        key for s in sessions
        if s.get("alive") and (key := _tmux_window_key(s))
    }
    sessions = [
        s for s in sessions
        if s.get("alive") or not ((key := _tmux_window_key(s)) and key in live_panes)
    ]
    if not include_dead:
        sessions = [s for s in sessions if s.get("alive")]
    from ..session_capabilities import session_capabilities
    for session in sessions:
        session["modeCapabilities"] = session_capabilities(session)
    _annotate_attention(user, sessions)
    return _sort_sessions(sessions)


# Waiting kinds (session_manager._WAITING_PATTERNS) that mean the agent asked a
# question, versus a prompt/dialog that blocks the pane until someone answers.
_QUESTION_KINDS = {"prompt", "choice", "plan", "ask_question"}


def _attention_key(session: dict) -> str:
    harness = str(session.get("harness") or session.get("kind") or "claude")
    return f"{harness}:{session.get('sessionId') or ''}"


def session_attention(session: dict, waiting_kind: str, seen_at: str | None) -> str:
    """Why a session needs its owner: question | blocked | unread | "".

    ``unread`` = the agent went idle after the owner last looked at it. A
    session the owner has never looked at gets a baseline instead (see
    _annotate_attention), so existing sessions don't all light up at once.
    """
    if not session.get("alive"):
        return ""
    status = str(session.get("runtimeStatus") or "")
    if status == "waiting":
        return "question" if waiting_kind in _QUESTION_KINDS else "blocked"
    last = str(session.get("lastActivity") or "")
    if status in {"idle", "background"} and last and seen_at and last > seen_at:
        return "unread"
    return ""


def _annotate_attention(user: CurrentUser, sessions: list[dict]) -> None:
    from ...core.state import global_activity_waiting_kind
    from ...ownership import get_session_seen, mark_sessions_seen
    try:
        seen = get_session_seen(user)
    except Exception:  # noqa: BLE001 - attention is decoration, never block the list
        seen = {}
    baseline: dict[str, str] = {}
    for session in sessions:
        key = _attention_key(session)
        last = str(session.get("lastActivity") or "")
        if key not in seen and last and session.get("alive"):
            baseline[key] = last
        session["attentionKey"] = key
        session["seenAt"] = seen.get(key) or baseline.get(key) or ""
        session["waitingKind"] = global_activity_waiting_kind.get(key, "")
        session["attention"] = session_attention(session, session["waitingKind"], seen.get(key))
    if baseline and user.user_id:
        try:
            mark_sessions_seen(user, baseline, only_missing=True)
        except Exception:  # noqa: BLE001
            pass


_alias_depth: contextvars.ContextVar[int] = contextvars.ContextVar("moss_alias_depth", default=0)


def get_cached_agent_session(session_id: str, harness: str | None = None) -> dict | None:
    """Return only an in-memory discovery result; never invoke a harness."""
    candidates = [_cache_key(harness)] if harness else list(default_registry.names())
    discovery_ran = False
    with _DISCOVERY_CACHE_LOCK:
        for key in candidates:
            indexed = _SESSION_ID_CACHE.get((key, session_id))
            if indexed:
                return dict(indexed)
            cached = _DISCOVERY_CACHE.get(key)
            if cached is None:
                continue
            discovery_ran = True
            for item in cached[1]:
                if str(item.get("sessionId") or "") == session_id:
                    return dict(item)
    if (not harness or _cache_key(harness) == "claude") and _alias_depth.get() == 0:
        # A conversation Claude continued into a new transcript: clients holding
        # the old id (saved links, stale sidebar entries, a pane binding) get the
        # live successor. The transcript's continued-in chain is authoritative.
        from ..session_alias import resolve_continuation
        successor = resolve_continuation(session_id)
        if successor:
            token = _alias_depth.set(1)
            try:
                live = get_cached_agent_session(successor, harness)
            finally:
                _alias_depth.reset(token)
            if live:
                return {**live, "continuedFrom": live.get("continuedFrom") or session_id}
    persisted = _persisted_history_identity(session_id, harness)
    if persisted is not None and discovery_ran:
        # Discovery has run for this harness but did NOT return this id, so it is
        # no longer a live session — it was killed, or the pane rotated to a new
        # UUID via /new or /clear. Serve its transcript as read-only history,
        # never as a live, pane-bound card (that was the /new rendering bug).
        # During cold restart warming (no discovery yet) we keep the persisted
        # `alive` so a live session shows immediately instead of looking dead.
        persisted["alive"] = False
        persisted.pop("tmuxSession", None)
        persisted.pop("inTmux", None)
    return persisted


def get_agent_session(session_id: str, harness: str | None = None) -> dict | None:
    # History/status polling already has a fresh discovery snapshot in the
    # service cache. Resolve by id there first instead of falling through to
    # Codex's expensive JSONL/tmux/process scan on every request. Lifecycle
    # operations explicitly clear this cache when identities can change.
    cached = get_cached_agent_session(session_id, harness)
    if cached:
        return cached
    return default_registry.get_session(session_id, harness)


def get_agent_status(session_id: str, harness: str | None = None) -> dict:
    result = default_registry.status(session_id, harness)
    if not result:
        return {"success": False, "error": "Session not found"}
    return result


def get_agent_cwd(session_id: str, harness: str | None = None) -> tuple[str | None, str | None]:
    meta = get_agent_session(session_id, harness)
    if not meta:
        return None, None
    return meta.get("cwd"), meta.get("harness") or meta.get("kind")
