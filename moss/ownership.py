"""Session owner registry for logical-user filtering."""

from __future__ import annotations

import json
import fcntl
import threading
from contextlib import contextmanager
from functools import wraps
import os
import re
import secrets
import shutil
import subprocess
import time
from typing import Any

from .auth import CurrentUser


STATE_FILE = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "session_owners.json")
DEFAULT_SHOW_SHARED_SESSIONS = True
SHARE_PERMISSIONS = {"read", "write"}


# Serialize the entire read/modify/write operation, not just file replacement.
# flock protects independent worker processes; RLock protects threads and allows
# compound mutations (claims/bindings) to call other mutations without deadlock.
_STATE_LOCK = threading.RLock()
_STATE_TRANSACTION = threading.local()


def _reset_transaction_locks_after_fork() -> None:
    global _STATE_LOCK, _STATE_TRANSACTION
    # A child must neither inherit a locked thread mutex nor retain the parent's
    # flock descriptor (which would share the parent's open-file description).
    fd = getattr(_STATE_TRANSACTION, "fd", None)
    if fd is not None:
        os.close(fd)
    _STATE_LOCK = threading.RLock()
    _STATE_TRANSACTION = threading.local()


os.register_at_fork(after_in_child=_reset_transaction_locks_after_fork)


@contextmanager
def _state_transaction():
    with _STATE_LOCK:
        if getattr(_STATE_TRANSACTION, "depth", 0):
            _STATE_TRANSACTION.depth += 1
            try:
                yield
            finally:
                _STATE_TRANSACTION.depth -= 1
            return
        # Lock a stable sidecar: STATE_FILE itself is replaced atomically on save.
        lock_path = STATE_FILE + ".lock"
        os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            _STATE_TRANSACTION.fd = fd
            _STATE_TRANSACTION.depth = 1
            try:
                yield
            finally:
                _STATE_TRANSACTION.depth = 0
                _STATE_TRANSACTION.fd = None
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _transactional_mutation(func):
    @wraps(func)
    def wrapped(*args, **kwargs):
        with _state_transaction():
            return func(*args, **kwargs)
    return wrapped


def _empty_state() -> dict[str, Any]:
    return {
        "tmux": {},
        "sessions": {},
        "hidden_sessions": {},
        "user_preferences": {},
        "session_pins": {},
        "session_archives": {},
        "session_groups": {},
        "fork_families": {},
        "session_names": {},
        "collab_rooms": {},
        "collab_room_share_links": {},
        "session_shares": {},
        "session_share_links": {},
        "session_seen": {},
    }


def _load() -> dict[str, Any]:
    if not os.path.isfile(STATE_FILE):
        return _empty_state()
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _empty_state()
        data.setdefault("tmux", {})
        data.setdefault("sessions", {})
        data.setdefault("hidden_sessions", {})
        data.setdefault("user_preferences", {})
        data.setdefault("session_pins", {})
        data.setdefault("session_archives", {})
        data.setdefault("session_groups", {})
        data.setdefault("fork_families", {})
        data.setdefault("session_names", {})
        data.setdefault("collab_rooms", {})
        data.setdefault("collab_room_share_links", {})
        data.setdefault("session_shares", {})
        data.setdefault("session_share_links", {})
        data.setdefault("session_seen", {})
        return data
    except Exception:
        return _empty_state()


@_transactional_mutation
def _save(data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    # Rolling backups: every write snapshots the previous file so a stray
    # delete, a half-written clobber from a concurrent writer, or a bad
    # deploy can be traced and restored instead of silently lost (2026-09-28:
    # collab_rooms vanished with no surviving evidence because the only
    # copy was overwritten in place).
    try:
        if os.path.isfile(STATE_FILE) and os.path.getsize(STATE_FILE) > 0:
            backup_dir = os.path.join(os.path.dirname(STATE_FILE), "state_backups")
            os.makedirs(backup_dir, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            shutil.copy2(STATE_FILE, os.path.join(backup_dir, f"session_owners-{stamp}.json"))
            backups = sorted(f for f in os.listdir(backup_dir) if f.startswith("session_owners-"))
            for old in backups[:-20]:
                try:
                    os.unlink(os.path.join(backup_dir, old))
                except OSError:
                    pass
    except OSError:
        pass
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False, sort_keys=True)
    os.replace(tmp, STATE_FILE)


def _owner(user: CurrentUser) -> dict[str, Any]:
    return {
        "user_id": user.user_id,
        "username": user.username,
        "updated_at": int(time.time()),
    }


def _owner_from_path_for_user(path: str | None, user: CurrentUser) -> dict[str, Any] | None:
    """Infer ownership for pre-ACL sessions stored under a user's workspace."""
    path = str(path or "")
    username = str(user.username or "").strip()
    if not path or not username:
        return None
    markers = (
        f"/workspace/{username}/",
        f"/workspace-{username}/",
        f"/gpfsspace-{username}/",
        f"/gpfs-{username}/",
        f"/gpfs-{username}-",
    )
    normalized = path if path.endswith("/") else path + "/"
    if any(marker in normalized for marker in markers):
        return {
            "user_id": user.user_id,
            "username": user.username,
            "updated_at": int(time.time()),
            "inferred": True,
        }
    return None


def get_user_preferences(user: CurrentUser) -> dict[str, bool]:
    stored = _load().get("user_preferences", {}).get(user.user_id, {})
    show_shared = stored.get("show_shared_sessions", DEFAULT_SHOW_SHARED_SESSIONS)
    return {"show_shared_sessions": bool(show_shared)}


@_transactional_mutation
def set_user_preferences(user: CurrentUser, *, show_shared_sessions: bool) -> dict[str, bool]:
    data = _load()
    preferences = data["user_preferences"].setdefault(user.user_id, {})
    preferences["show_shared_sessions"] = bool(show_shared_sessions)
    preferences["username"] = user.username
    preferences["updated_at"] = int(time.time())
    _save(data)
    return get_user_preferences(user)


def list_session_pins(user: CurrentUser) -> list[dict[str, Any]]:
    pins = _load().get("session_pins", {}).get(user.user_id, [])
    return [dict(pin) for pin in pins if isinstance(pin, dict)]


@_transactional_mutation
def pin_session(user: CurrentUser, pin: dict[str, Any]) -> list[dict[str, Any]]:
    key = str(pin.get("key") or "").strip()
    if not key:
        raise ValueError("pin key is required")
    now = int(time.time())
    clean = {
        "key": key,
        "sessionId": str(pin.get("sessionId") or ""),
        "localSessionId": str(pin.get("localSessionId") or ""),
        "globalSessionId": str(pin.get("globalSessionId") or ""),
        "harness": str(pin.get("harness") or pin.get("kind") or "").lower(),
        "tmuxSession": str(pin.get("tmuxSession") or pin.get("inTmux") or pin.get("tmuxName") or ""),
        "title": str(pin.get("title") or pin.get("cwdShort") or pin.get("name") or key),
        "cwd": str(pin.get("cwd") or ""),
        "pinnedAt": int(pin.get("pinnedAt") or now),
        "lastSelectedAt": now,
    }
    data = _load()
    user_pins = [p for p in data["session_pins"].get(user.user_id, []) if isinstance(p, dict) and p.get("key") != key]
    user_pins.insert(0, clean)
    data["session_pins"][user.user_id] = user_pins[:24]
    _save(data)
    return list_session_pins(user)


@_transactional_mutation
def unpin_session(user: CurrentUser, key: str) -> list[dict[str, Any]]:
    key = str(key or "").strip()
    data = _load()
    user_pins = [p for p in data["session_pins"].get(user.user_id, []) if isinstance(p, dict) and p.get("key") != key]
    data["session_pins"][user.user_id] = user_pins
    _save(data)
    return list_session_pins(user)


def list_session_archives(user: CurrentUser) -> list[dict[str, Any]]:
    archives = _load().get("session_archives", {}).get(user.user_id, [])
    return [dict(item) for item in archives if isinstance(item, dict)]


@_transactional_mutation
def archive_session(user: CurrentUser, item: dict[str, Any]) -> list[dict[str, Any]]:
    key = str(item.get("key") or "").strip()
    if not key:
        raise ValueError("archive key is required")
    clean = {
        "key": key,
        "sessionId": str(item.get("sessionId") or ""),
        "harness": str(item.get("harness") or item.get("kind") or "").lower(),
        "tmuxSession": str(item.get("tmuxSession") or item.get("inTmux") or item.get("tmuxName") or ""),
        "title": str(item.get("title") or item.get("name") or key),
        "cwd": str(item.get("cwd") or ""),
        "archivedAt": int(time.time()),
    }
    data = _load()
    items = [entry for entry in data["session_archives"].get(user.user_id, [])
             if isinstance(entry, dict) and entry.get("key") != key]
    items.insert(0, clean)
    data["session_archives"][user.user_id] = items[:500]
    _save(data)
    return list_session_archives(user)


@_transactional_mutation
def unarchive_session(user: CurrentUser, key: str) -> list[dict[str, Any]]:
    data = _load()
    items = [entry for entry in data["session_archives"].get(user.user_id, [])
             if isinstance(entry, dict) and entry.get("key") != str(key or "").strip()]
    data["session_archives"][user.user_id] = items
    _save(data)
    return list_session_archives(user)


_SESSION_NAME_MAX = 120

_GROUP_NAME_MAX = 60
_GROUP_MAX_COUNT = 60
_GROUP_MAX_MEMBERS = 500

_HEX_COLOR_RE = re.compile(r"#(?:[0-9a-f]{3}|[0-9a-f]{6})")

# Groups are told apart at a glance by their accent rail, so a new group must not
# reuse a colour that is already on screen. Ordered so neighbouring groups differ
# in hue rather than only in lightness, and mid-tone enough to stay visible on
# both the light and the dark themes.
_GROUP_PALETTE = (
    "#ac4e31",  # terracotta (matches the default accent)
    "#2f6f9f",  # steel blue
    "#3f7f5b",  # pine
    "#8a5cab",  # violet
    "#b5852a",  # ochre
    "#4a6f8a",  # slate
    "#a04566",  # rose
    "#5f7a35",  # olive
)


def _clean_group_name(name: str, fallback: str = "New group") -> str:
    return " ".join(str(name or "").split())[:_GROUP_NAME_MAX] or fallback


def _clean_group_color(value: Any) -> str:
    """Accept only ``#rgb`` / ``#rrggbb``.

    The value is interpolated into a CSS custom property in the sidebar, so an
    arbitrary string from the API would be a styling injection point. Anything
    unrecognised becomes empty and falls back to the theme accent.
    """
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if not _HEX_COLOR_RE.fullmatch(text):
        return ""
    return text


def _pick_group_color(groups: list[dict[str, Any]]) -> str:
    """First palette colour not already in use, else the least-used one.

    Past _GROUP_PALETTE groups colours must repeat; spreading the repeats keeps
    the sidebar as readable as it can be."""
    used = [str(group.get("color") or "").lower() for group in groups]
    for color in _GROUP_PALETTE:
        if color not in used:
            return color
    return min(_GROUP_PALETTE, key=used.count)


def _assign_missing_colors(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give colourless groups a distinct palette colour, in place.

    Groups created before colours existed have ``color == ""`` and would all fall
    back to the theme accent, which is exactly the "can't tell them apart" problem.
    Colours that are already set are left alone, so a user's own choice is never
    taken from them.
    """
    claimed = {str(g.get("color") or "").lower() for g in groups if g.get("color")}
    spare = [color for color in _GROUP_PALETTE if color not in claimed]
    for index, group in enumerate(g for g in groups if not g.get("color")):
        group["color"] = spare[index % len(spare)] if spare else _GROUP_PALETTE[index % len(_GROUP_PALETTE)]
    return groups


def _normalize_group(raw: Any) -> dict[str, Any] | None:
    """Coerce a stored group record into its canonical shape.

    Tolerates hand-edited state: drops non-dict rows, de-duplicates members while
    preserving order, and clamps the member list so one runaway writer cannot
    bloat the shared state file.
    """
    if not isinstance(raw, dict):
        return None
    group_id = str(raw.get("id") or "").strip()
    if not group_id:
        return None
    members: list[str] = []
    seen: set[str] = set()
    for member in raw.get("members") or []:
        key = str(member or "").strip()
        # "local:pi:" (empty session id) came from adding a card before its
        # agent was discovered; it can never match a session again.
        if not key or key in seen or key.endswith(":"):
            continue
        seen.add(key)
        members.append(key)
        if len(members) >= _GROUP_MAX_MEMBERS:
            break
    return {
        "id": group_id,
        "name": _clean_group_name(raw.get("name")),
        "color": _clean_group_color(raw.get("color")),
        "collapsed": bool(raw.get("collapsed")),
        "archivedAt": int(raw.get("archivedAt") or 0),
        "order": int(raw.get("order") or 0),
        "members": members,
        "createdAt": int(raw.get("createdAt") or time.time()),
        "updatedAt": int(raw.get("updatedAt") or time.time()),
    }


def list_session_groups(user: CurrentUser) -> list[dict[str, Any]]:
    """Manual session groups for this user, in display order."""
    stored = _load().get("session_groups", {}).get(user.user_id, [])
    groups = [g for g in (_normalize_group(item) for item in stored) if g]
    groups.sort(key=lambda g: (g["order"], g["createdAt"]))
    return _assign_missing_colors(groups)


@_transactional_mutation
def _write_groups(data: dict[str, Any], user: CurrentUser, groups: list[dict[str, Any]]) -> None:
    for index, group in enumerate(groups):
        group["order"] = index
    data["session_groups"][user.user_id] = groups[:_GROUP_MAX_COUNT]
    _save(data)


@_transactional_mutation
def create_session_group(user: CurrentUser, name: str = "", color: str = "") -> dict[str, Any]:
    """Create an empty group and return it."""
    data = _load()
    groups = [g for g in (_normalize_group(item) for item in data["session_groups"].get(user.user_id, [])) if g]
    if len(groups) >= _GROUP_MAX_COUNT:
        raise ValueError(f"at most {_GROUP_MAX_COUNT} groups are supported")
    groups.sort(key=lambda g: (g["order"], g["createdAt"]))
    now = int(time.time())
    group = {
        "id": "grp_" + secrets.token_hex(6),
        "name": _clean_group_name(name),
        # Auto-assigned so groups are distinguishable without the user having to
        # pick a colour for every one of them. Compared against the colours the
        # sidebar actually shows, including ones backfilled for legacy groups.
        "color": _clean_group_color(color) or _pick_group_color(_assign_missing_colors(groups)),
        "collapsed": False,
        "archivedAt": 0,
        "order": len(groups),
        "members": [],
        "createdAt": now,
        "updatedAt": now,
    }
    groups.append(group)
    _write_groups(data, user, groups)
    return group


@_transactional_mutation
def update_session_group(user: CurrentUser, group_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Rename / recolor / collapse / reorder / replace members of one group."""
    group_id = str(group_id or "").strip()
    if not group_id:
        raise ValueError("group id is required")
    data = _load()
    groups = [g for g in (_normalize_group(item) for item in data["session_groups"].get(user.user_id, [])) if g]
    target = next((g for g in groups if g["id"] == group_id), None)
    if target is None:
        raise KeyError(group_id)
    if "name" in patch:
        target["name"] = _clean_group_name(patch.get("name"), target["name"])
    if "color" in patch:
        target["color"] = _clean_group_color(patch.get("color"))
    if "collapsed" in patch:
        target["collapsed"] = bool(patch.get("collapsed"))
    if "members" in patch:
        replacement = _normalize_group({"id": group_id, "members": patch.get("members")})
        target["members"] = replacement["members"] if replacement else []
    target["updatedAt"] = int(time.time())
    groups.sort(key=lambda g: (g["order"], g["createdAt"]))
    # Persist backfilled colours on the first write so the assignment stops being
    # order-dependent once a legacy group is touched.
    _assign_missing_colors(groups)
    if "order" in patch:
        try:
            desired = max(0, min(len(groups) - 1, int(patch.get("order"))))
        except (TypeError, ValueError):
            desired = None
        if desired is not None:
            groups.remove(target)
            groups.insert(desired, target)
    _write_groups(data, user, groups)
    return target


@_transactional_mutation
def archive_session_group(user: CurrentUser, group_id: str) -> dict[str, Any]:
    """Atomically archive a group and every current member reference.

    Group metadata and membership remain intact. Archive rows created by this
    operation carry archiveGroupId so restore removes only this batch and does
    not unarchive a session the user archived independently.
    """
    group_id = str(group_id or "").strip()
    data = _load()
    groups = [g for g in (_normalize_group(item) for item in data["session_groups"].get(user.user_id, [])) if g]
    target = next((g for g in groups if g["id"] == group_id), None)
    if target is None:
        raise KeyError(group_id)
    now = int(time.time())
    target["archivedAt"] = now
    target["updatedAt"] = now
    archives = [dict(entry) for entry in data["session_archives"].get(user.user_id, []) if isinstance(entry, dict)]
    existing = {str(entry.get("key") or "") for entry in archives}
    created = []
    for key in target["members"]:
        if key in existing:
            continue
        entry = {
            "key": key, "sessionId": "", "harness": "", "tmuxSession": "",
            "title": key, "cwd": "", "archivedAt": now, "archiveGroupId": group_id,
        }
        archives.append(entry)
        created.append(key)
    archives.sort(key=lambda entry: int(entry.get("archivedAt") or 0), reverse=True)
    data["session_archives"][user.user_id] = archives[:500]
    _write_groups(data, user, groups)
    return {"group": target, "groups": list_session_groups(user), "archives": list_session_archives(user), "archivedKeys": created}


@_transactional_mutation
def restore_session_group(user: CurrentUser, group_id: str) -> dict[str, Any]:
    """Restore a group and only archive rows created with that group batch."""
    group_id = str(group_id or "").strip()
    data = _load()
    groups = [g for g in (_normalize_group(item) for item in data["session_groups"].get(user.user_id, [])) if g]
    target = next((g for g in groups if g["id"] == group_id), None)
    if target is None:
        raise KeyError(group_id)
    target["archivedAt"] = 0
    target["updatedAt"] = int(time.time())
    archives = [entry for entry in data["session_archives"].get(user.user_id, [])
                if isinstance(entry, dict) and str(entry.get("archiveGroupId") or "") != group_id]
    data["session_archives"][user.user_id] = archives
    _write_groups(data, user, groups)
    return {"group": target, "groups": list_session_groups(user), "archives": list_session_archives(user)}


def delete_session_group(user: CurrentUser, group_id: str) -> list[dict[str, Any]]:
    """Delete a group. Sessions themselves are untouched — groups are a view."""
    group_id = str(group_id or "").strip()
    data = _load()
    groups = [g for g in (_normalize_group(item) for item in data["session_groups"].get(user.user_id, [])) if g]
    groups = [g for g in groups if g["id"] != group_id]
    groups.sort(key=lambda g: (g["order"], g["createdAt"]))
    _write_groups(data, user, groups)
    return list_session_groups(user)


@_transactional_mutation
def set_session_group_member(
    user: CurrentUser,
    group_id: str,
    key: str,
    *,
    member: bool,
) -> list[dict[str, Any]]:
    """Add or remove one session key.

    Membership is exclusive: adding a session to a group removes it from every
    other group, so the sidebar never has to decide which of two groups owns a
    row. ``group_id`` may be empty when ``member`` is False, which drops the key
    from all groups (the "drag back out" case).
    """
    key = str(key or "").strip()
    if not key or (member and key.endswith(":")):
        raise ValueError("session key is required")
    group_id = str(group_id or "").strip()
    data = _load()
    groups = [g for g in (_normalize_group(item) for item in data["session_groups"].get(user.user_id, [])) if g]
    groups.sort(key=lambda g: (g["order"], g["createdAt"]))
    if member and not any(g["id"] == group_id for g in groups):
        raise KeyError(group_id)
    now = int(time.time())
    for group in groups:
        if key in group["members"]:
            group["members"] = [m for m in group["members"] if m != key]
            group["updatedAt"] = now
    if member:
        for group in groups:
            if group["id"] == group_id:
                group["members"] = (group["members"] + [key])[:_GROUP_MAX_MEMBERS]
                group["updatedAt"] = now
    _write_groups(data, user, groups)
    return list_session_groups(user)


def _session_group_member_keys(meta: dict[str, Any]) -> set[str]:
    """Every group-member key that could reference this session.

    Mirrors sessionKey()/sessionGroupKeys() in static/index.html: groups store
    ``<node>:<harness>:<id>`` / ``<node>:<harness>:tmux:<pane>`` keys (node is
    'local' off-cluster) plus the globalSessionId pin key when present. Kill
    paths use this to find memberships no matter which key variant was stored.
    """
    harness = str(meta.get("harness") or meta.get("kind") or meta.get("agentType") or "claude").strip().lower()
    node = str(meta.get("fleetNodeId") or meta.get("nodeId") or "local").strip() or "local"
    keys: set[str] = set()
    gsid = str(meta.get("globalSessionId") or "").strip()
    if gsid:
        keys.add(gsid)
    ids = {str(meta.get(k) or "").strip() for k in ("localSessionId", "sessionId")}
    ids.discard("")
    for sid in ids:
        keys.add(f"{node}:{harness}:{sid}")
        if node != "local":
            keys.add(f"local:{harness}:{sid}")
    pane = str(meta.get("tmuxSession") or meta.get("tmux") or "").strip()
    if pane:
        pane = pane.split(":", 1)[0]
        keys.add(f"{node}:{harness}:tmux:{pane}")
        if node != "local":
            keys.add(f"local:{harness}:tmux:{pane}")
    return keys


@_transactional_mutation
def remove_session_from_all_groups(meta: dict[str, Any]) -> dict[str, Any]:
    """Drop every group membership referencing a killed/removed session.

    Groups live in per-owner namespaces, but a reference to a dead session is
    dead for everyone, so scan all owners in one read-modify-write pass.
    Called from kill paths in services/agent_sessions.py.
    """
    keys = _session_group_member_keys(meta or {})
    if not keys:
        return {"removed": 0, "groups": []}
    data = _load()
    owners = data.setdefault("session_groups", {})
    removed = 0
    touched: list[str] = []
    now = int(time.time())
    for uid, raw_groups in list(owners.items()):
        groups = [g for g in (_normalize_group(item) for item in raw_groups or []) if g]
        changed = False
        for group in groups:
            kept = [k for k in group["members"] if k not in keys]
            if len(kept) != len(group["members"]):
                removed += len(group["members"]) - len(kept)
                group["members"] = kept
                group["updatedAt"] = now
                changed = True
                touched.append(f"{uid}:{group['name']}")
        if changed:
            owners[uid] = groups
    if removed:
        _save(data)
    return {"removed": removed, "groups": touched}


def _fork_member_key(harness: str, session_id: str) -> str:
    return f"{str(harness).lower()}:{str(session_id or '').strip()}"


def _group_identity_keys(harness: str, session_id: str, meta: dict[str, Any] | None = None) -> set[str]:
    """Return durable sidebar-group aliases for one logical session."""
    raw_harness = str(harness or "").strip().lower()
    session_id = str(session_id or "").strip()
    if not raw_harness or not session_id:
        return set()
    harnesses = {raw_harness}
    node = str((meta or {}).get("fleetNodeId") or (meta or {}).get("nodeId") or "local").strip() or "local"
    ids = {session_id}
    for field in ("sessionId", "localSessionId"):
        value = str((meta or {}).get(field) or "").strip()
        if value:
            ids.add(value)
    keys = {str((meta or {}).get("globalSessionId") or "").strip()}
    for item_harness in harnesses:
        for item_id in ids:
            keys.update({item_id, f"{item_harness}:{item_id}", f"local:{item_harness}:{item_id}", f"{node}:{item_harness}:{item_id}"})
        pane = str((meta or {}).get("tmuxSession") or (meta or {}).get("inTmux") or (meta or {}).get("tmuxName") or "").split(":", 1)[0]
        if pane:
            keys.update({f"local:{item_harness}:tmux:{pane}", f"{node}:{item_harness}:tmux:{pane}"})
    keys.discard("")
    return keys


def session_group_context(user: CurrentUser, meta: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the caller's live sidebar-group context for a resolved session."""
    harness = str(meta.get("harness") or meta.get("kind") or meta.get("agentType") or "").lower()
    session_id = str(meta.get("localSessionId") or meta.get("sessionId") or "")
    aliases = _group_identity_keys(harness, session_id, meta)
    result = []
    for group in list_session_groups(user):
        if aliases.intersection(group.get("members") or []):
            result.append({
                "id": group["id"], "name": group["name"], "color": group.get("color", ""),
                "updatedAt": group.get("updatedAt"), "memberKeys": list(group.get("members") or []),
            })
    return result


def list_fork_families(user: CurrentUser) -> list[dict[str, Any]]:
    """Persistent fork lineage for the owner's sidebar.

    Families outlive individual processes. Killing a member marks it ended but
    never deletes the family or rewrites the remaining members into unrelated
    sessions.
    """
    raw = _load().get("fork_families", {}).get(user.user_id, {})
    if not isinstance(raw, dict):
        return []
    families = []
    for family in raw.values():
        if not isinstance(family, dict) or not family.get("id"):
            continue
        families.append({**family, "members": list(family.get("members") or [])})
    return sorted(families, key=lambda item: (item.get("createdAt", 0), item.get("id", "")))


@_transactional_mutation
def register_fork_family_member(
    user: CurrentUser,
    *,
    parent_session_id: str,
    child_session_id: str,
    parent_harness: str,
    child_harness: str,
    parent_meta: dict[str, Any] | None = None,
    child_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    parent_session_id = str(parent_session_id or "").strip()
    child_session_id = str(child_session_id or "").strip()
    if not parent_session_id or not child_session_id:
        raise ValueError("parent and child session ids are required")
    data = _load()
    owner_families = data.setdefault("fork_families", {}).setdefault(user.user_id, {})
    parent_key = _fork_member_key(parent_harness, parent_session_id)
    child_key = _fork_member_key(child_harness, child_session_id)
    family = next(
        (item for item in owner_families.values()
         if any(member.get("key") == parent_key for member in item.get("members", []))),
        None,
    )
    now = int(time.time())
    if family is None:
        family = {
            "id": "fork_" + secrets.token_hex(8),
            "rootKey": parent_key,
            "createdAt": now,
            "updatedAt": now,
            "members": [],
        }
        owner_families[family["id"]] = family
    members = {member.get("key"): dict(member) for member in family.get("members", []) if member.get("key")}
    members.setdefault(parent_key, {
        "key": parent_key, "sessionId": parent_session_id, "harness": parent_harness,
        "parentKey": None, "ended": False, "joinedAt": now,
    })
    child = members.get(child_key, {})
    child.update({
        "key": child_key, "sessionId": child_session_id, "harness": child_harness,
        "parentKey": parent_key, "ended": False, "joinedAt": child.get("joinedAt", now),
    })
    members[child_key] = child
    family["members"] = list(members.values())
    family["updatedAt"] = now

    # A manual group is a durable project bucket. A fork of a grouped session
    # must become an explicit member using its final native UUID; otherwise the
    # child can disappear as soon as the UI switches harness tabs and loses the
    # provisional tmux row. Match all known aliases so legacy tmux anchors work.
    parent_aliases = _group_identity_keys(parent_harness, parent_session_id, parent_meta)
    child_keys = _group_identity_keys(child_harness, child_session_id, child_meta)
    canonical_child_key = str((child_meta or {}).get("globalSessionId") or "").strip()
    if not canonical_child_key:
        canonical_harness = str(child_harness or "").strip().lower()
        canonical_child_key = f"local:{canonical_harness}:{child_session_id}"
    for group in data.setdefault("session_groups", {}).get(user.user_id, []) or []:
        group_members = [str(key) for key in group.get("members") or [] if str(key)]
        if parent_aliases.intersection(group_members):
            # Membership is exclusive. Remove stale aliases for this child from
            # every group before adding its canonical key beside the parent.
            for owner_group in data["session_groups"].get(user.user_id, []) or []:
                owner_group["members"] = [key for key in owner_group.get("members") or [] if key not in child_keys]
            if canonical_child_key not in (group.get("members") or []):
                group["members"] = (group.get("members") or []) + [canonical_child_key]
            group["updatedAt"] = now
            break
    _save(data)
    return dict(family)


@_transactional_mutation
def mark_fork_family_member_ended(meta: dict[str, Any]) -> dict[str, Any]:
    session_id = str(meta.get("localSessionId") or meta.get("sessionId") or "").strip()
    harness = str(meta.get("harness") or meta.get("kind") or "").strip().lower()
    if not session_id or not harness:
        return {"updated": 0}
    key = _fork_member_key(harness, session_id)
    data = _load()
    updated = 0
    now = int(time.time())
    for owner_families in data.setdefault("fork_families", {}).values():
        for family in (owner_families or {}).values():
            for member in family.get("members", []):
                if member.get("key") == key and not member.get("ended"):
                    member["ended"] = True
                    member["endedAt"] = now
                    family["updatedAt"] = now
                    updated += 1
    if updated:
        _save(data)
    return {"updated": updated}


def list_session_names(user: CurrentUser) -> dict[str, str]:
    """``session id -> display name`` overrides for this user.

    Names are a per-user display label, deliberately not a tmux rename: the tmux
    name is part of the session id, and renaming it would orphan this user's
    ownership records, pins, archives and attention rows.
    """
    stored = _load().get("session_names", {}).get(user.user_id, {})
    if not isinstance(stored, dict):
        return {}
    return {str(k): str(v) for k, v in stored.items() if str(k) and str(v)}


@_transactional_mutation
def set_session_name(user: CurrentUser, session_id: str, name: str) -> str:
    """Set or clear a display name. Empty name removes the override."""
    session_id = str(session_id or "").strip()
    if not session_id:
        raise ValueError("session id is required")
    clean = " ".join(str(name or "").split())[:_SESSION_NAME_MAX]
    data = _load()
    names = data["session_names"].setdefault(user.user_id, {})
    if not isinstance(names, dict):
        names = {}
        data["session_names"][user.user_id] = names
    if clean:
        names[session_id] = clean
    else:
        names.pop(session_id, None)
    _save(data)
    return clean


@_transactional_mutation
def set_tmux_owner(tmux_name: str, user: CurrentUser) -> None:
    if not tmux_name:
        return
    data = _load()
    data["tmux"][tmux_name] = _owner(user)
    _save(data)


@_transactional_mutation
def set_session_owner(session_id: str, user: CurrentUser) -> None:
    if not session_id:
        return
    data = _load()
    data["sessions"][session_id] = _owner(user)
    _save(data)


@_transactional_mutation
def hide_session(session_id: str, user: CurrentUser) -> None:
    if not session_id:
        return
    data = _load()
    data["hidden_sessions"][session_id] = {
        "user_id": user.user_id,
        "username": user.username,
        "updated_at": int(time.time()),
    }
    _save(data)


def is_hidden(session_id: str) -> bool:
    if not session_id:
        return False
    return session_id in _load().get("hidden_sessions", {})


@_transactional_mutation
def get_tmux_owner(tmux_name: str) -> dict[str, Any] | None:
    if not tmux_name:
        return None
    owner = _load().get("tmux", {}).get(tmux_name)
    if owner:
        return owner
    try:
        uid = subprocess.run(
            ["tmux", "show-environment", "-t", tmux_name, "CC_OWNER_USER_ID"],
            capture_output=True, text=True, timeout=2,
        )
        uname = subprocess.run(
            ["tmux", "show-environment", "-t", tmux_name, "CC_OWNER_USERNAME"],
            capture_output=True, text=True, timeout=2,
        )
        if uid.returncode == 0 and "=" in uid.stdout:
            user_id = uid.stdout.strip().split("=", 1)[1]
            username = uname.stdout.strip().split("=", 1)[1] if uname.returncode == 0 and "=" in uname.stdout else user_id
            owner = {"user_id": user_id, "username": username, "updated_at": int(time.time())}
            data = _load()
            data["tmux"][tmux_name] = owner
            _save(data)
            return owner
    except Exception:
        return None
    return None


def get_session_owner(session_id: str) -> dict[str, Any] | None:
    if not session_id:
        return None
    return _load().get("sessions", {}).get(session_id)


@_transactional_mutation
def _set_tmux_owner_record(tmux_name: str, owner: dict[str, Any]) -> None:
    if not tmux_name or not owner:
        return
    data = _load()
    data["tmux"][tmux_name] = {
        "user_id": owner.get("user_id"),
        "username": owner.get("username"),
        "updated_at": int(time.time()),
    }
    _save(data)


def user_id_from_username(username: str) -> str:
    username = str(username or "").strip()
    if username.startswith("user:"):
        return username.lower()
    return "user:" + username.lower()


def session_share_key(session: dict | None) -> str:
    """Return the ACL key for a concrete agent session."""
    if not session:
        return ""
    global_id = str(session.get("globalSessionId") or "").strip()
    if global_id:
        return global_id
    session_id = str(session.get("sessionId") or "").strip()
    harness = str(session.get("harness") or session.get("kind") or session.get("agentType") or "").strip().lower()
    if session_id and harness:
        return f"{harness}:{session_id}"
    return session_id


def _legacy_session_share_key(session: dict | None) -> str:
    return str((session or {}).get("sessionId") or "").strip()


def _session_share_lookup_keys(session: dict | None) -> list[str]:
    keys: list[str] = []
    for key in (session_share_key(session), _legacy_session_share_key(session)):
        if key and key not in keys:
            keys.append(key)
    return keys


def _share_permission_rank(permission: str | None) -> int:
    return 2 if permission == "write" else (1 if permission == "read" else 0)


def _share_for_user(data: dict[str, Any], session: dict | None, user: CurrentUser) -> dict[str, Any] | None:
    for key in _session_share_lookup_keys(session):
        shares = data.get("session_shares", {}).get(key, {}).get("grants", {})
        grant = shares.get(user.user_id)
        if grant:
            return grant
        grant = shares.get(user_id_from_username(user.username))
        if grant:
            return grant
    return None


def list_session_shares(session_id: str) -> list[dict[str, Any]]:
    grants = _load().get("session_shares", {}).get(session_id, {}).get("grants", {})
    return [
        {"userId": user_id, **grant}
        for user_id, grant in sorted(grants.items(), key=lambda item: item[0])
    ]


@_transactional_mutation
def grant_session_share(
    session_id: str,
    target_username: str,
    permission: str,
    actor: CurrentUser,
) -> dict[str, Any]:
    if not session_id:
        raise ValueError("session_id is required")
    target_username = str(target_username or "").strip()
    if not target_username:
        raise ValueError("username is required")
    permission = str(permission or "read").strip().lower()
    if permission not in SHARE_PERMISSIONS:
        raise ValueError("permission must be read or write")
    target_user_id = user_id_from_username(target_username)
    now = int(time.time())
    data = _load()
    session_share = data["session_shares"].setdefault(session_id, {"grants": {}})
    grants = session_share.setdefault("grants", {})
    grants[target_user_id] = {
        "userId": target_user_id,
        "username": target_username[5:] if target_username.startswith("user:") else target_username,
        "permission": permission,
        "createdByUserId": actor.user_id,
        "createdByUsername": actor.username,
        "updatedAt": now,
    }
    _save(data)
    return grants[target_user_id]


@_transactional_mutation
def update_session_share(
    session_id: str,
    target_user_id: str,
    permission: str,
    actor: CurrentUser,
) -> dict[str, Any] | None:
    """Change the permission of an existing share grant in place.

    Returns the updated grant, or ``None`` when no grant exists for the target
    user (so callers can answer 404 instead of silently creating one). Raises
    ``ValueError`` for an invalid permission. Unlike ``grant_session_share``
    this never creates a new grant and preserves the recorded username and
    creator, only touching ``permission`` and the ``updated*`` bookkeeping.
    """
    permission = str(permission or "").strip().lower()
    if permission not in SHARE_PERMISSIONS:
        raise ValueError("permission must be read or write")
    target_user_id = user_id_from_username(target_user_id)
    data = _load()
    grants = data.get("session_shares", {}).get(session_id, {}).get("grants", {})
    grant = grants.get(target_user_id)
    if not grant:
        return None
    grant["permission"] = permission
    grant["updatedAt"] = int(time.time())
    grant["updatedByUserId"] = actor.user_id
    grant["updatedByUsername"] = actor.username
    _save(data)
    return grant


@_transactional_mutation
def revoke_session_share(
    session_id: str,
    target_user_id: str,
    *,
    session: dict | None = None,
) -> bool:
    """Remove canonical and legacy grants together so fallback cannot restore access."""
    data = _load()
    keys = list(dict.fromkeys([session_id, *_session_share_lookup_keys(session)]))
    target_user_id = user_id_from_username(target_user_id)
    removed = False
    for key in keys:
        shares = data.get("session_shares", {}).get(key, {}).get("grants", {})
        if shares.pop(target_user_id, None) is not None:
            removed = True
    if removed:
        _save(data)
    return removed


@_transactional_mutation
def create_session_share_link(
    session_key: str,
    session_id: str,
    harness: str,
    actor: CurrentUser,
    *,
    permission: str = "read",
    frozen: bool = False,
    frozen_message_count: int | None = None,
    frozen_at: int | None = None,
) -> dict[str, Any]:
    if not session_key:
        raise ValueError("session_key is required")
    if permission not in ("read", "write"):
        permission = "read"
    # Writable conversations must display new replies, not a frozen snapshot.
    frozen = bool(frozen) and permission != "write"
    token = secrets.token_urlsafe(18)
    now = int(time.time())
    record = {
        "token": token,
        "sessionKey": session_key,
        "sessionId": session_id,
        "harness": harness,
        "permission": permission,
        "frozen": bool(frozen),
        "frozenMessageCount": int(frozen_message_count or 0) if frozen else None,
        "frozenAt": int(frozen_at or now) if frozen else None,
        "createdByUserId": actor.user_id,
        "createdByUsername": actor.username,
        "createdAt": now,
        "updatedAt": now,
    }
    data = _load()
    data.setdefault("session_share_links", {})[token] = record
    _save(data)
    return record


def get_session_share_link(token: str) -> dict[str, Any] | None:
    token = str(token or "").strip()
    if not token:
        return None
    record = _load().get("session_share_links", {}).get(token)
    return dict(record) if isinstance(record, dict) else None


@_transactional_mutation
def bind_session_to_tmux_owner(session_id: str, tmux_name: str) -> dict[str, Any] | None:
    owner = get_session_owner(session_id)
    if owner:
        return owner
    owner = get_tmux_owner(tmux_name)
    if not owner:
        return None
    data = _load()
    data["sessions"][session_id] = owner
    _save(data)
    return owner


@_transactional_mutation
def bind_session_owner(session_id: str, owner: dict[str, Any]) -> dict[str, Any] | None:
    """Persist an owner for a session that has no tmux (e.g. headless codex
    exec sessions).  Idempotent: keeps the first recorded owner."""
    if not session_id or not owner:
        return None
    existing = get_session_owner(session_id)
    if existing:
        return existing
    data = _load()
    data["sessions"][session_id] = {
        "user_id": owner.get("user_id"),
        "username": owner.get("username"),
        "updated_at": int(time.time()),
    }
    _save(data)
    return data["sessions"][session_id]


def annotate_tmux(session: dict) -> dict:
    tmux_name = session.get("name", "")
    owner = get_tmux_owner(tmux_name)
    if not owner:
        for sid_key in ("claudeSessionId", "codexSessionId", "agentSessionId", "sessionId"):
            owner = get_session_owner(str(session.get(sid_key) or ""))
            if owner:
                _set_tmux_owner_record(tmux_name, owner)
                break
    if owner:
        session["ownerUserId"] = owner.get("user_id")
        session["ownerUsername"] = owner.get("username")
    return session


def annotate_agent_session(session: dict, *, allow_slow_lookup: bool = True) -> dict:
    sid = session.get("sessionId", "")
    owner = get_session_owner(sid)
    tmux_name = _resolve_agent_tmux_name(session, allow_slow_lookup=allow_slow_lookup)
    if not owner and tmux_name:
        owner = bind_session_to_tmux_owner(sid, tmux_name)
    if not owner and session.get("harness") == "codex":
        # Headless codex sessions (codex exec) have no tmux; the headless
        # service recorded the owner at create time.  Best effort fallback in
        # case the persistent binding is missing (e.g. sessions created before
        # this feature or a wiped runtime dir).
        try:
            from .services.codex_headless import headless_session_meta

            meta = headless_session_meta(sid)
            owner_id = str(meta.get("owner") or "")
            if owner_id:
                username = owner_id.split(":", 1)[-1] if ":" in owner_id else owner_id
                owner = bind_session_owner(sid, {"user_id": owner_id, "username": username})
        except Exception:
            owner = None
    if owner:
        session["ownerUserId"] = owner.get("user_id")
        session["ownerUsername"] = owner.get("username")
    return session


def _resolve_agent_tmux_name(session: dict, *, allow_slow_lookup: bool = True) -> str:
    tmux_name = str(session.get("inTmux") or session.get("tmuxName") or session.get("tmuxSession") or "").split(":", 1)[0]
    sid = session.get("sessionId", "")
    if allow_slow_lookup and not tmux_name and sid:
        try:
            from .sessions.claude_discovery import _find_session_tmux_pane

            pane, _ = _find_session_tmux_pane(sid)
            tmux_name = str(pane or "").split(":", 1)[0]
        except Exception:
            tmux_name = ""
    return tmux_name


def session_share_permission(session: dict | None, user: CurrentUser) -> str:
    if not session:
        return ""
    annotated = annotate_agent_session(dict(session))
    owner_user_id = annotated.get("ownerUserId")
    if user.is_admin:
        return "owner"
    if owner_user_id == user.user_id:
        return "owner"
    grant = _share_for_user(_load(), annotated, user)
    permission = str((grant or {}).get("permission") or "")
    return permission if permission in SHARE_PERMISSIONS else ""


def is_local_operator(user: CurrentUser) -> bool:
    """True for the default unauthenticated single-tenant identity.

    ``auth.py`` documents MOSS's user model as a product-level view separator,
    not an OS boundary, and ``MOSS_DEFAULT_USER`` defaults to ``shared``. That
    identity therefore operates the whole box.

    Read, write, and list visibility must all agree on this predicate. They
    used to disagree: the sidebar listed owned sessions while history/status
    answered 403, so a row appeared in the list but opened blank. Deployments
    that need real separation set ``MOSS_DEFAULT_USER`` or require login, which
    makes this predicate false and restores the per-owner checks below.
    """
    return user.user_id == "user:shared"


def can_read_session(session: dict | None, user: CurrentUser) -> bool:
    if not session:
        return False
    if is_local_operator(user):
        return True
    annotated = annotate_agent_session(dict(session))
    if can_access_owner(annotated.get("ownerUserId"), user):
        return True
    if not annotated.get("ownerUserId") and _owner_from_path_for_user(annotated.get("cwd"), user):
        return True
    return _share_permission_rank(session_share_permission(annotated, user)) >= _share_permission_rank("read")


def can_write_session(session: dict | None, user: CurrentUser) -> bool:
    if not session:
        return False
    if is_local_operator(user):
        return True
    annotated = annotate_agent_session(dict(session))
    owner_user_id = annotated.get("ownerUserId")
    if user.is_admin or owner_user_id == user.user_id:
        return True
    if not owner_user_id and _owner_from_path_for_user(annotated.get("cwd"), user):
        return True
    return _share_permission_rank(session_share_permission(annotated, user)) >= _share_permission_rank("write")


def can_manage_session(session: dict | None, user: CurrentUser) -> bool:
    if not session:
        return False
    annotated = annotate_agent_session(dict(session))
    return bool(user.is_admin or annotated.get("ownerUserId") == user.user_id)


def can_access_owner(
    owner_user_id: str | None,
    user: CurrentUser,
    show_shared_sessions: bool | None = None,
) -> bool:
    if user.is_admin:
        return True
    if owner_user_id == user.user_id:
        return True
    if not owner_user_id or owner_user_id == "user:shared":
        if show_shared_sessions is None:
            show_shared_sessions = get_user_preferences(user)["show_shared_sessions"]
        return show_shared_sessions
    return False


def _visible_in_default_list(
    owner_user_id: str | None,
    user: CurrentUser,
    show_shared_sessions: bool,
) -> bool:
    """List visibility is a personal view preference, not the permission model."""
    if owner_user_id == user.user_id:
        return True
    if is_local_operator(user):
        return True
    if not owner_user_id or owner_user_id == "user:shared":
        return show_shared_sessions
    return False


def filter_owned(items: list[dict], user: CurrentUser, kind: str) -> list[dict]:
    out = []
    data = _load()
    stored = data.get("user_preferences", {}).get(user.user_id, {})
    show_shared = bool(stored.get("show_shared_sessions", DEFAULT_SHOW_SHARED_SESSIONS))
    hidden_sessions = data.get("hidden_sessions", {})
    session_owners = data.get("sessions", {})
    tmux_owners = data.get("tmux", {})
    custom_names = data.get("session_names", {}).get(user.user_id, {})
    if not isinstance(custom_names, dict):
        custom_names = {}
    for item in items:
        if kind != "tmux" and item.get("sessionId", "") in hidden_sessions:
            continue
        annotated = item
        # Surface the user's display name so the session list, chat header and
        # exports all agree without a second round trip.
        custom = custom_names.get(str(item.get("sessionId") or ""))
        if custom:
            annotated["_customName"] = str(custom)
        if kind == "tmux":
            tmux_name = item.get("name", "")
            owner = tmux_owners.get(tmux_name)
            if not owner:
                for sid_key in ("claudeSessionId", "codexSessionId", "agentSessionId", "sessionId"):
                    owner = session_owners.get(str(item.get(sid_key) or ""))
                    if owner:
                        _set_tmux_owner_record(tmux_name, owner)
                        break
        else:
            sid = item.get("sessionId", "")
            owner = session_owners.get(sid)
            tmux_name = str(item.get("inTmux") or item.get("tmuxName") or item.get("tmuxSession") or "").split(":", 1)[0]
            if not owner and tmux_name:
                owner = tmux_owners.get(tmux_name)
            if not owner:
                owner = _owner_from_path_for_user(item.get("cwd"), user)
        if owner:
            annotated["ownerUserId"] = owner.get("user_id")
            annotated["ownerUsername"] = owner.get("username")
        elif kind == "tmux" and not annotated.get("ownerUserId"):
            annotated["accessLevel"] = "claimable"
            out.append(annotated)
            continue
        if _visible_in_default_list(annotated.get("ownerUserId"), user, show_shared):
            annotated["accessLevel"] = "owner" if annotated.get("ownerUserId") == user.user_id else "read"
            out.append(annotated)
            continue
        grant = _share_for_user(data, annotated, user) if kind != "tmux" else None
        permission = str((grant or {}).get("permission") or "")
        if permission not in SHARE_PERMISSIONS:
            permission = ""
        if permission:
            annotated["accessLevel"] = permission
            annotated["sharedWithMe"] = True
            out.append(annotated)
    return out


def owns_tmux(tmux_name: str, user: CurrentUser) -> bool:
    owner = get_tmux_owner(tmux_name)
    return can_access_owner(owner.get("user_id") if owner else None, user)


def owns_session(session: dict | None, user: CurrentUser) -> bool:
    return can_read_session(session, user)


def _is_claimable(owner_user_id: str | None, user: CurrentUser) -> bool:
    return not owner_user_id or owner_user_id == "user:shared" or owner_user_id == user.user_id


@_transactional_mutation
def claim_tmux(tmux_name: str, user: CurrentUser) -> tuple[bool, str]:
    owner = get_tmux_owner(tmux_name)
    owner_user_id = owner.get("user_id") if owner else None
    if not _is_claimable(owner_user_id, user):
        return False, "Session is already owned by another user"
    set_tmux_owner(tmux_name, user)
    return True, ""


@_transactional_mutation
def claim_agent_session(session: dict, user: CurrentUser) -> tuple[bool, str]:
    sid = session.get("sessionId", "")
    if not sid:
        return False, "Session ID is required"

    owner = get_session_owner(sid)
    owner_user_id = owner.get("user_id") if owner else None
    if not _is_claimable(owner_user_id, user):
        return False, "Session is already owned by another user"

    tmux_name = _resolve_agent_tmux_name(session)
    if tmux_name:
        tmux_owner = get_tmux_owner(tmux_name)
        tmux_owner_user_id = tmux_owner.get("user_id") if tmux_owner else None
        if not _is_claimable(tmux_owner_user_id, user):
            return False, "The attached tmux session is already owned by another user"

    set_session_owner(sid, user)
    if tmux_name:
        set_tmux_owner(tmux_name, user)
    return True, ""


# ── Per-owner "last seen" marks ───────────────────────────────────────────
# A session "has a new reply" when its lastActivity is newer than the time the
# owner last looked at it. Keyed by "<harness>:<sessionId>", value ISO time.
_SEEN_MAX = 500


def get_session_seen(user: CurrentUser) -> dict[str, str]:
    marks = _load().get("session_seen", {}).get(user.user_id, {})
    return {str(k): str(v) for k, v in marks.items()} if isinstance(marks, dict) else {}


@_transactional_mutation
def mark_sessions_seen(user: CurrentUser, marks: dict[str, str], *, only_missing: bool = False) -> dict[str, str]:
    """Record seen times; never move a mark backwards. ``only_missing`` seeds a
    baseline for sessions the owner has no mark for yet (no change otherwise)."""
    clean = {str(k)[:300]: str(v)[:40] for k, v in (marks or {}).items() if k and v}
    if not clean:
        return get_session_seen(user)
    data = _load()
    current = data["session_seen"].setdefault(user.user_id, {})
    changed = False
    for key, value in clean.items():
        old = current.get(key)
        if old is None or (not only_missing and value > old):
            current[key] = value
            changed = True
    if changed:
        if len(current) > _SEEN_MAX:
            for key in sorted(current, key=current.get)[: len(current) - _SEEN_MAX]:
                current.pop(key, None)
        _save(data)
    return dict(current)
