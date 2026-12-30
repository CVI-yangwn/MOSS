"""Council and member CRUD plus session card resolution."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from typing import Any

from ..orchestrator import _DB_LOCK, _connect
from .store import _VALID_DEADLOCK_POLICIES, _append_event, _ensure_tables, _row_to_council
from .git_context import collect_council_worktrees, inspect_member_git


# ---------------------------------------------------------------------------
# CRUD & Slot Management
# ---------------------------------------------------------------------------

_GENERIC_WIN_NAMES = frozenset({
    "bash", "zsh", "sh", "fish", "tmux", "python", "python3", "node",
    "claude", "codex", "agy", "hermes",
})


def _tmux_window_name_for_target(pane_id: str = "", tmux_session: str = "") -> str:
    """Resolve the live tmux window name (e.g. 'rebuild_society', 'sturct', 'shencha')."""
    target = (pane_id or "").strip() or (tmux_session or "").strip()
    if not target:
        return ""
    try:
        proc = subprocess.run(
            ["tmux", "display-message", "-p", "-t", target, "#{window_name}"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _pick_session_display_name(
    *,
    custom_name: str = "",
    window_name: str = "",
    title: str = "",
    preview: str = "",
    cwd_short: str = "",
    tmux_session: str = "",
    session_id: str = "",
) -> str:
    """Prefer explicit custom name, then meaningful tmux window name, then non-generic title."""
    if custom_name.strip():
        return custom_name.strip()
    wn = window_name.strip()
    if wn and wn.lower() not in _GENERIC_WIN_NAMES:
        return wn
    t = title.strip()
    cs = cwd_short.strip()
    if t and t != cs:
        return t
    if preview.strip():
        return preview.strip()[:60]
    if wn:
        return f"{tmux_session.split(':', 1)[0]}/{wn}" if ":" in tmux_session else wn
    return t or cs or (session_id[:8] if session_id else "session")


def _resolve_session_card(user, session_id: str, harness: str = "") -> dict[str, Any] | None:
    from ...ownership import can_read_session, list_session_names
    from ..agents.discovery import get_agent_session

    sid = (session_id or "").strip()
    if not sid:
        return None
    meta = get_agent_session(sid, (harness or "").strip() or None)
    if not meta or not can_read_session(meta, user):
        return None
    eff_harness = str(meta.get("harness") or meta.get("kind") or harness or "claude")
    local_sid = str(meta.get("localSessionId") or meta.get("sessionId") or sid)
    cwd = str(meta.get("cwd") or "")
    pane_id = str(meta.get("tmuxPaneId") or "")
    tmux_sess = str(meta.get("tmuxSession") or meta.get("inTmux") or "")
    git_info = inspect_member_git(cwd)
    try:
        custom_names = list_session_names(user)
    except Exception:  # noqa: BLE001
        custom_names = {}
    custom = str(
        meta.get("_customName")
        or custom_names.get(local_sid)
        or custom_names.get(sid)
        or custom_names.get(f"{eff_harness}:{local_sid}")
        or ""
    ).strip()
    win_name = _tmux_window_name_for_target(pane_id, tmux_sess)
    title = str(meta.get("title") or "").strip()
    preview = str(meta.get("lastUserMessage") or "").strip().splitlines()[0][:60] if meta.get("lastUserMessage") else ""
    display = _pick_session_display_name(
        custom_name=custom,
        window_name=win_name,
        title=title,
        preview=preview,
        cwd_short=str(meta.get("cwdShort") or ""),
        tmux_session=tmux_sess,
        session_id=local_sid,
    )
    return {
        "sessionId": local_sid,
        "harness": eff_harness,
        "tmuxPaneId": pane_id,
        "tmuxSession": tmux_sess,
        "windowName": win_name,
        "cwd": cwd,
        "displayName": display,
        "gitBranch": git_info.get("branch") or "",
        "gitHead": (git_info.get("head") or "")[:12],
        "gitDirty": bool(git_info.get("dirty")),
        "gitStatusHash": git_info.get("statusHash") or "",
        "isGit": bool(git_info.get("isGit")),
    }


def _refresh_slot_display(slot: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(slot, dict) or not slot.get("sessionId"):
        return slot
    win_name = _tmux_window_name_for_target(str(slot.get("tmuxPaneId") or ""), str(slot.get("tmuxSession") or ""))
    if win_name and win_name.lower() not in _GENERIC_WIN_NAMES:
        out = dict(slot)
        out["windowName"] = win_name
        # Replace generic repo-folder displayName (e.g. 'society') with the actual window name
        cwd_short = os.path.basename(str(slot.get("cwd") or "").rstrip("/"))
        cur_name = str(slot.get("displayName") or "").strip()
        if not cur_name or cur_name == cwd_short or cur_name == str(slot.get("sessionId") or "")[:8]:
            out["displayName"] = win_name
        return out
    return slot


def _with_worktrees(council: dict[str, Any] | None) -> dict[str, Any] | None:
    if not council:
        return council
    out = dict(council)
    if isinstance(out.get("mediator"), dict) and out["mediator"].get("sessionId"):
        out["mediator"] = _refresh_slot_display(out["mediator"])
    if isinstance(out.get("members"), list):
        out["members"] = [_refresh_slot_display(m) for m in out["members"]]
    out["availableWorktrees"] = collect_council_worktrees(out)
    return out


def list_merge_councils(user) -> list[dict[str, Any]]:
    _ensure_tables()
    with _DB_LOCK, _connect() as conn:
        if getattr(user, "is_admin", False):
            rows = conn.execute("SELECT * FROM merge_councils ORDER BY updated_at DESC LIMIT 50").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM merge_councils WHERE owner_user_id = ? ORDER BY updated_at DESC LIMIT 50",
                (user.user_id,),
            ).fetchall()
    return [_with_worktrees(_row_to_council(r)) or _row_to_council(r) for r in rows]


def get_merge_council(user, council_id: str) -> dict[str, Any] | None:
    _ensure_tables()
    with _DB_LOCK, _connect() as conn:
        row = conn.execute("SELECT * FROM merge_councils WHERE id = ?", (council_id,)).fetchone()
    if not row:
        return None
    item = _row_to_council(row)
    if not getattr(user, "is_admin", False) and item["ownerUserId"] != user.user_id:
        return None
    return _with_worktrees(item)


def _load_council_raw(council_id: str) -> dict[str, Any] | None:
    _ensure_tables()
    with _DB_LOCK, _connect() as conn:
        row = conn.execute("SELECT * FROM merge_councils WHERE id = ?", (council_id,)).fetchone()
    return _row_to_council(row) if row else None


def _save_council(council_id: str, **fields) -> dict[str, Any] | None:
    col_map = {
        "name": "name",
        "mediator": ("mediator_json", True),
        "members": ("members_json", True),
        "deadlockPolicy": "deadlock_policy",
        "maxRounds": "max_rounds",
        "authorVerify": "author_verify",
        "instructions": "instructions",
        "state": "state",
        "context": ("context_json", True),
        "plan": ("plan_json", True),
        "activeClusterId": "active_cluster_id",
        "currentRound": "current_round",
        "reopenCount": "reopen_count",
        "consultationCount": "consultation_count",
        "auditCount": "audit_count",
        "mediatorCursor": "mediator_cursor",
        "pendingMembers": ("pending_members_json", True),
        "clusterState": ("cluster_state_json", True),
        "ledger": ("ledger_json", True),
        "deadlock": ("deadlock_json", True),
        "mergeResult": ("merge_result_json", True),
        "events": ("events_json", True),
        "lastError": "last_error",
    }
    sets = ["updated_at = ?"]
    params: list[Any] = [time.time()]
    for key, val in fields.items():
        spec = col_map.get(key)
        if not spec:
            continue
        if isinstance(spec, tuple):
            col, _ = spec
            sets.append(f"{col} = ?")
            params.append(json.dumps(val, ensure_ascii=False))
        else:
            sets.append(f"{spec} = ?")
            if key == "authorVerify":
                params.append(1 if bool(val) else 0)
            else:
                params.append(val)
    params.append(council_id)
    with _DB_LOCK, _connect() as conn:
        conn.execute(f"UPDATE merge_councils SET {', '.join(sets)} WHERE id = ?", params)
        row = conn.execute("SELECT * FROM merge_councils WHERE id = ?", (council_id,)).fetchone()
    return _row_to_council(row) if row else None


def create_merge_council(
    user,
    name: str = "",
    deadlock_policy: str = "human_tiebreak",
    max_rounds: int = 3,
    instructions: str = "",
    author_verify: bool = True,
) -> dict[str, Any]:
    _ensure_tables()
    cid = f"mc_{uuid.uuid4().hex[:10]}"
    now = time.time()
    policy = deadlock_policy if deadlock_policy in _VALID_DEADLOCK_POLICIES else "human_tiebreak"
    rounds = max(1, min(8, int(max_rounds or 3)))
    clean_name = (name or "").strip() or f"合并框 {cid[-4:]}"
    events = _append_event([], "created", f"Created Merge Box '{clean_name}'")
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO merge_councils (
                id, owner_user_id, owner_username, name, deadlock_policy, max_rounds,
                author_verify, instructions, state, events_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?)
            """,
            (
                cid, user.user_id, getattr(user, "username", "") or "", clean_name,
                policy, rounds, 1 if author_verify else 0, (instructions or "").strip(),
                json.dumps(events, ensure_ascii=False), now, now,
            ),
        )
        row = conn.execute("SELECT * FROM merge_councils WHERE id = ?", (cid,)).fetchone()
    return {"success": True, "council": _row_to_council(row)}


def update_merge_council(
    user,
    council_id: str,
    *,
    name: str | None = None,
    deadlock_policy: str | None = None,
    max_rounds: int | None = None,
    instructions: str | None = None,
    author_verify: bool | None = None,
) -> dict[str, Any]:
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    updates: dict[str, Any] = {}
    if name is not None and name.strip():
        updates["name"] = name.strip()[:120]
    if deadlock_policy is not None:
        if deadlock_policy not in _VALID_DEADLOCK_POLICIES:
            return {"success": False, "error": f"Invalid deadlockPolicy: {deadlock_policy}"}
        updates["deadlockPolicy"] = deadlock_policy
    if max_rounds is not None:
        updates["maxRounds"] = max(1, min(8, int(max_rounds)))
    if author_verify is not None:
        updates["authorVerify"] = bool(author_verify)
    if instructions is not None:
        updates["instructions"] = instructions.strip()
    saved = _save_council(council_id, **updates) if updates else council
    return {"success": True, "council": saved}


def delete_merge_council(user, council_id: str) -> dict[str, Any]:
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    with _DB_LOCK, _connect() as conn:
        conn.execute("DELETE FROM merge_councils WHERE id = ?", (council_id,))
    return {"success": True}


def set_council_mediator(user, council_id: str, session_id: str = "", harness: str = "") -> dict[str, Any]:
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    if not (session_id or "").strip():
        events = _append_event(council["events"], "mediator_cleared", "Cleared Mediator slot")
        saved = _save_council(council_id, mediator={}, events=events)
        return {"success": True, "council": saved}
    card = _resolve_session_card(user, session_id, harness)
    if not card:
        return {"success": False, "error": "Session not found or forbidden"}
    # Remove same session from members list if it was previously placed there
    members = [
        m for m in council["members"]
        if not (m.get("sessionId") == card["sessionId"] and m.get("harness") == card["harness"])
    ]
    events = _append_event(council["events"], "mediator_set", f"Assigned Mediator: {card['displayName']} ({card['harness']})")
    saved = _with_worktrees(_save_council(council_id, mediator=card, members=members, events=events))
    return {"success": True, "council": saved}


def update_council_mediator_cwd(user, council_id: str, cwd: str) -> dict[str, Any]:
    """Bind the Mediator slot to a specific git worktree / working directory."""
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    med = dict(council.get("mediator") or {})
    if not med.get("sessionId"):
        return {"success": False, "error": "Assign a Mediator first"}
    clean_cwd = os.path.abspath(os.path.expanduser((cwd or "").strip()))
    if not clean_cwd or not os.path.isdir(clean_cwd):
        return {"success": False, "error": f"Directory not found: {cwd}"}
    git_info = inspect_member_git(clean_cwd)
    med.update({
        "cwd": clean_cwd,
        "gitBranch": git_info.get("branch") or "",
        "gitHead": (git_info.get("head") or "")[:12],
        "gitDirty": bool(git_info.get("dirty")),
        "gitStatusHash": git_info.get("statusHash") or "",
        "isGit": bool(git_info.get("isGit")),
    })
    events = _append_event(
        council["events"],
        "mediator_worktree",
        f"Bound Mediator worktree -> {med['gitBranch'] or os.path.basename(clean_cwd)} ({clean_cwd})",
    )
    saved = _with_worktrees(_save_council(council_id, mediator=med, events=events))
    return {"success": True, "council": saved}


def add_council_member(
    user,
    council_id: str,
    session_id: str,
    harness: str = "",
    role: str = "",
) -> dict[str, Any]:
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    card = _resolve_session_card(user, session_id, harness)
    if not card:
        return {"success": False, "error": "Session not found or forbidden"}
    med = council.get("mediator") or {}
    if med.get("sessionId") == card["sessionId"] and med.get("harness") == card["harness"]:
        return {"success": False, "error": "This session is already assigned as the Mediator"}
    members = list(council["members"])
    for existing in members:
        if existing.get("sessionId") == card["sessionId"] and existing.get("harness") == card["harness"]:
            return {"success": True, "council": _with_worktrees(council)}
    used_nums = {
        int(m["memberId"][1:])
        for m in members
        if isinstance(m.get("memberId"), str) and re.fullmatch(r"M\d+", m["memberId"])
    }
    next_num = 1
    while next_num in used_nums:
        next_num += 1
    member_id = f"M{next_num}"
    eff_role = role if role in {"author", "advisor"} else ("author" if card.get("isGit") else "advisor")
    entry = {**card, "memberId": member_id, "role": eff_role}
    members.append(entry)
    events = _append_event(council["events"], "member_added", f"Added {member_id}: {card['displayName']} ({card['harness']}, {eff_role})")
    saved = _with_worktrees(_save_council(council_id, members=members, events=events))
    return {"success": True, "council": saved}


def update_council_member(
    user,
    council_id: str,
    member_id: str,
    *,
    cwd: str | None = None,
    role: str | None = None,
) -> dict[str, Any]:
    """Update a member slot's bound worktree directory and/or role (author | advisor)."""
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    members = [dict(m) for m in (council.get("members") or [])]
    target = next((m for m in members if m.get("memberId") == member_id), None)
    if not target:
        return {"success": False, "error": "Member not found"}
    notes = []
    if cwd is not None and cwd.strip():
        clean_cwd = os.path.abspath(os.path.expanduser(cwd.strip()))
        if not os.path.isdir(clean_cwd):
            return {"success": False, "error": f"Directory not found: {cwd}"}
        git_info = inspect_member_git(clean_cwd)
        target.update({
            "cwd": clean_cwd,
            "gitBranch": git_info.get("branch") or "",
            "gitHead": (git_info.get("head") or "")[:12],
            "gitDirty": bool(git_info.get("dirty")),
            "gitStatusHash": git_info.get("statusHash") or "",
            "isGit": bool(git_info.get("isGit")),
        })
        notes.append(f"worktree={target['gitBranch'] or os.path.basename(clean_cwd)} ({clean_cwd})")
    if role is not None and role.strip():
        clean_role = role.strip().lower()
        if clean_role not in {"author", "advisor"}:
            return {"success": False, "error": f"Invalid role: {role}"}
        target["role"] = clean_role
        notes.append(f"role={clean_role}")
    events = _append_event(council["events"], "member_updated", f"Updated {member_id}: {', '.join(notes) or 'refreshed'}")
    saved = _with_worktrees(_save_council(council_id, members=members, events=events))
    return {"success": True, "council": saved}


def remove_council_member(user, council_id: str, member_id: str) -> dict[str, Any]:
    council = get_merge_council(user, council_id)
    if not council:
        return {"success": False, "error": "Merge council not found"}
    members = [m for m in council["members"] if m.get("memberId") != member_id]
    if len(members) == len(council["members"]):
        return {"success": False, "error": "Member not found"}
    events = _append_event(council["events"], "member_removed", f"Removed {member_id} from slot")
    saved = _with_worktrees(_save_council(council_id, members=members, events=events))
    return {"success": True, "council": saved}
