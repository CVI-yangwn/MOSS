"""Public delegation and supervision-loop CRUD and actions."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from typing import Any

from .store import (
    _DB_LOCK,
    _VALID_CONTEXT_MODES,
    _VALID_EDGE_TYPES,
    _VALID_MODES,
    _connect,
    _row_to_delegation,
    _row_to_loop,
)
from .context import (
    _reply_fingerprint,
    _session_history_snapshot,
    _session_turn_snapshot,
    collect_git_context,
)
from .prompts import (
    build_challenge_prompt,
    build_delegation_prompt,
    build_handoff_prompt,
    build_review_prompt,
)
from .targets import _resolve_live_anchor_sid, _resolve_or_create_target_session


# ── Public CRUD & Actions ────────────────────────────────────────────────────


def create_delegation(
    *,
    user,
    parent_session_id: str,
    parent_harness: str,
    target_harness: str,
    task_prompt: str,
    target_session_id: str = "",
    context_mode: str = "git_diff",
    auto_report_back: bool = True,
    cwd: str = "",
) -> dict[str, Any]:
    from ...ownership import can_write_session
    from ..agents.discovery import get_agent_session
    from ..agents.control import send_agent_message

    prompt_clean = (task_prompt or "").strip()
    if not prompt_clean:
        return {"success": False, "error": "taskPrompt is required"}
    ctx_mode = context_mode if context_mode in _VALID_CONTEXT_MODES else "git_diff"
    parent_meta = get_agent_session(parent_session_id, parent_harness or None)
    if not parent_meta:
        return {"success": False, "error": "Parent session not found"}
    if not can_write_session(parent_meta, user):
        return {"success": False, "error": "Forbidden"}

    eff_cwd = cwd or str(parent_meta.get("cwd") or "")
    eff_parent_harness = str(parent_meta.get("harness") or parent_meta.get("kind") or parent_harness)
    _, parent_reply = _session_history_snapshot(parent_session_id, eff_parent_harness)
    git_ctx = collect_git_context(eff_cwd) if ctx_mode in {"git_diff", "both"} else {"hasChanges": False}
    full_prompt = build_delegation_prompt(
        parent_harness=eff_parent_harness,
        task_prompt=prompt_clean,
        context_mode=ctx_mode,
        parent_reply=parent_reply,
        git_ctx=git_ctx,
    )
    resolved = _resolve_or_create_target_session(
        target_harness=target_harness,
        target_session_id=target_session_id,
        cwd=eff_cwd,
        user=user,
        name_prefix="del",
        initial_prompt=None if target_session_id else full_prompt,
    )
    if not resolved.get("success"):
        return resolved
    child_meta = resolved["meta"]
    if target_session_id and not can_write_session(child_meta, user):
        return {"success": False, "error": "Forbidden on target session"}

    child_sid = str(child_meta.get("sessionId") or "")
    child_harness = str(child_meta.get("harness") or child_meta.get("kind") or target_harness)
    child_pane = str(child_meta.get("tmuxPaneId") or "")
    child_tmux = str(child_meta.get("tmuxSession") or child_meta.get("inTmux") or "")
    child_cursor, _ = _session_history_snapshot(child_sid, child_harness) if not resolved.get("created") else (0, "")
    # When creating a fresh child session, initial_prompt was already passed at launch,
    # avoiding a startup race where the new CLI has not registered its session yet.
    sent = {"success": True} if resolved.get("created") else send_agent_message(child_sid, full_prompt, child_harness)
    now = time.time()
    delegation_id = "del_" + uuid.uuid4().hex[:12]
    status = "running" if sent.get("success") else "failed"
    err = "" if sent.get("success") else str(sent.get("error") or "Send failed")
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO delegations (
                id, owner_user_id, owner_username, parent_session_id, parent_harness,
                parent_pane_id, child_session_id, child_harness, child_pane_id, child_tmux,
                cwd, task_prompt, context_mode, auto_report_back, status, child_cursor,
                result_summary, error, created_at, updated_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?)
            """,
            (
                delegation_id, user.user_id, user.username, parent_session_id, eff_parent_harness,
                str(parent_meta.get("tmuxPaneId") or ""), child_sid, child_harness, child_pane, child_tmux,
                eff_cwd, prompt_clean, ctx_mode, 1 if auto_report_back else 0, status, child_cursor,
                err, now, now, now if status == "failed" else None,
            ),
        )
        row = conn.execute("SELECT * FROM delegations WHERE id = ?", (delegation_id,)).fetchone()
    return {"success": status == "running", "delegation": _row_to_delegation(row), "error": err}


def list_delegations(user, parent_session_id: str = "", limit: int = 30) -> list[dict[str, Any]]:
    with _DB_LOCK, _connect() as conn:
        if user.is_admin:
            if parent_session_id:
                rows = conn.execute(
                    "SELECT * FROM delegations WHERE parent_session_id = ? ORDER BY created_at DESC LIMIT ?",
                    (parent_session_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM delegations ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        else:
            if parent_session_id:
                rows = conn.execute(
                    "SELECT * FROM delegations WHERE owner_user_id = ? AND parent_session_id = ? ORDER BY created_at DESC LIMIT ?",
                    (user.user_id, parent_session_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM delegations WHERE owner_user_id = ? ORDER BY created_at DESC LIMIT ?",
                    (user.user_id, limit),
                ).fetchall()
    return [_row_to_delegation(r) for r in rows]


def cancel_delegation(user, delegation_id: str) -> dict[str, Any]:
    now = time.time()
    with _DB_LOCK, _connect() as conn:
        row = conn.execute("SELECT * FROM delegations WHERE id = ?", (delegation_id,)).fetchone()
        if not row:
            return {"success": False, "error": "Delegation not found"}
        if not user.is_admin and row["owner_user_id"] != user.user_id:
            return {"success": False, "error": "Forbidden"}
        conn.execute(
            "UPDATE delegations SET status = 'cancelled', updated_at = ?, completed_at = ? WHERE id = ?",
            (now, now, delegation_id),
        )
        updated = conn.execute("SELECT * FROM delegations WHERE id = ?", (delegation_id,)).fetchone()
    return {"success": True, "delegation": _row_to_delegation(updated)}


def create_supervision_loop(
    *,
    user,
    builder_session_id: str,
    builder_harness: str,
    reviewer_harness: str = "codex",
    reviewer_session_id: str = "",
    edge_type: str = "review",
    mode: str = "confirm",
    max_rounds: int = 3,
    require_diff: bool = True,
    instructions: str = "",
    name: str = "",
    cwd: str = "",
) -> dict[str, Any]:
    from ...ownership import can_write_session
    from ..agents.discovery import get_agent_session

    eff_mode = mode if mode in _VALID_MODES else "confirm"
    eff_edge_type = edge_type if edge_type in _VALID_EDGE_TYPES else "review"
    eff_max_rounds = max(1, min(int(max_rounds or 3), 10))
    builder_meta = get_agent_session(builder_session_id, builder_harness or None)
    if not builder_meta:
        return {"success": False, "error": "Builder session not found"}
    if not can_write_session(builder_meta, user):
        return {"success": False, "error": "Forbidden on builder session"}

    custom_cwd = os.path.abspath(os.path.expanduser((cwd or "").strip())) if (cwd or "").strip() else ""
    eff_cwd = custom_cwd if (custom_cwd and os.path.isdir(custom_cwd)) else str(builder_meta.get("cwd") or "")
    eff_builder_harness = str(builder_meta.get("harness") or builder_meta.get("kind") or builder_harness)
    resolved = _resolve_or_create_target_session(
        target_harness=reviewer_harness,
        target_session_id=reviewer_session_id,
        cwd=eff_cwd,
        user=user,
        name_prefix="rev",
    )
    if not resolved.get("success"):
        return resolved
    reviewer_meta = resolved["meta"]
    if reviewer_session_id and not can_write_session(reviewer_meta, user):
        return {"success": False, "error": "Forbidden on reviewer session"}

    rev_sid = str(reviewer_meta.get("sessionId") or "")
    rev_harness = str(reviewer_meta.get("harness") or reviewer_meta.get("kind") or reviewer_harness)
    if rev_sid == builder_session_id and rev_harness == eff_builder_harness:
        return {"success": False, "error": "Builder and reviewer cannot be the same session"}

    builder_cursor, _ = _session_history_snapshot(builder_session_id, eff_builder_harness)
    reviewer_cursor, _ = _session_history_snapshot(rev_sid, rev_harness)
    loop_id = "loop_" + uuid.uuid4().hex[:12]
    now = time.time()
    arrow = "⚡→" if eff_edge_type == "handoff" else "→"
    loop_name = (name or "").strip() or f"{eff_builder_harness} {arrow} {rev_harness} ({os.path.basename(eff_cwd) or 'workspace'})"

    with _DB_LOCK, _connect() as conn:
        conn.execute(
            """
            INSERT INTO supervision_loops (
                id, owner_user_id, owner_username, name, cwd,
                builder_harness, builder_session_id, builder_pane_id, builder_tmux,
                reviewer_harness, reviewer_session_id, reviewer_pane_id, reviewer_tmux,
                mode, edge_type, max_rounds, require_diff, current_round, state,
                last_diff_hash, last_builder_cursor, last_reviewer_cursor,
                pending_review_json, rounds_json, instructions, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'watching', '', ?, ?, '{}', '[]', ?, ?, ?)
            """,
            (
                loop_id, user.user_id, user.username, loop_name, eff_cwd,
                eff_builder_harness, builder_session_id,
                str(builder_meta.get("tmuxPaneId") or ""),
                str(builder_meta.get("tmuxSession") or builder_meta.get("inTmux") or ""),
                rev_harness, rev_sid,
                str(reviewer_meta.get("tmuxPaneId") or ""),
                str(reviewer_meta.get("tmuxSession") or reviewer_meta.get("inTmux") or ""),
                eff_mode, eff_edge_type, eff_max_rounds, 1 if require_diff else 0,
                builder_cursor, reviewer_cursor, (instructions or "").strip(), now, now,
            ),
        )
        row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
    return {"success": True, "loop": _row_to_loop(row)}


def list_supervision_loops(user, builder_session_id: str = "") -> list[dict[str, Any]]:
    with _DB_LOCK, _connect() as conn:
        if user.is_admin:
            if builder_session_id:
                rows = conn.execute(
                    "SELECT * FROM supervision_loops WHERE builder_session_id = ? ORDER BY updated_at DESC",
                    (builder_session_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM supervision_loops ORDER BY updated_at DESC").fetchall()
        else:
            if builder_session_id:
                rows = conn.execute(
                    "SELECT * FROM supervision_loops WHERE owner_user_id = ? AND builder_session_id = ? ORDER BY updated_at DESC",
                    (user.user_id, builder_session_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM supervision_loops WHERE owner_user_id = ? ORDER BY updated_at DESC",
                    (user.user_id,),
                ).fetchall()
    return [_row_to_loop(r) for r in rows]


def get_supervision_loop(user, loop_id: str) -> dict[str, Any] | None:
    with _DB_LOCK, _connect() as conn:
        row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
    if not row:
        return None
    if not user.is_admin and row["owner_user_id"] != user.user_id:
        return None
    return _row_to_loop(row)


def _dispatch_review_for_loop(loop_id: str, *, force: bool = False, extra_instructions: str = "") -> dict[str, Any]:
    """Package builder summary + git diff and send to the loop's reviewer."""
    from ..agents.control import send_agent_message

    with _DB_LOCK, _connect() as conn:
        row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
        if not row:
            return {"success": False, "error": "Loop not found"}
        loop = _row_to_loop(row)

    if not force and loop["state"] not in ("watching", "approved"):
        return {"success": False, "error": f"Loop is in state {loop['state']}"}

    # Pipeline handoff edge: forward upstream summary + instructions (+ optional diff) to downstream agent
    if loop.get("edgeType") == "handoff":
        builder = loop["builder"]
        downstream = loop["reviewer"]
        live_builder_sid = _resolve_live_anchor_sid(
            builder["sessionId"], builder["harness"], builder.get("tmuxPaneId", ""), builder.get("tmuxSession", ""),
        )
        live_down_sid = _resolve_live_anchor_sid(
            downstream["sessionId"], downstream["harness"], downstream.get("tmuxPaneId", ""), downstream.get("tmuxSession", ""),
        )
        builder_cursor, builder_user_prompt, builder_reply = _session_turn_snapshot(live_builder_sid, builder["harness"])
        reply_fp = _reply_fingerprint(builder_reply)
        git_ctx = collect_git_context(loop["cwd"])
        handoff_fp = hashlib.sha256(f"{reply_fp}:{git_ctx.get('diffHash', '')}".encode()).hexdigest()[:16] if (reply_fp or git_ctx.get("diffHash")) else ""
        if not force and handoff_fp and handoff_fp == loop["lastDiffHash"]:
            return {"success": True, "skipped": True, "reason": "same_output", "loop": loop}
        if not force and not handoff_fp and builder_cursor > 0 and builder_cursor == loop["lastBuilderCursor"]:
            return {"success": True, "skipped": True, "reason": "same_cursor", "loop": loop}
        commit_advanced = bool(
            not git_ctx.get("hasChanges")
            and git_ctx.get("headSha")
            and git_ctx.get("diffHash")
            and handoff_fp
            and handoff_fp != loop.get("lastDiffHash")
        )
        if not force and loop["requireDiff"] and not git_ctx.get("hasChanges") and not commit_advanced:
            return {"success": True, "skipped": True, "reason": "no_diff", "loop": loop}
        effective_git = dict(git_ctx)
        if not effective_git.get("hasChanges") and effective_git.get("commitDiff"):
            effective_git["status"] = f"[Committed] {effective_git.get('commitStatus') or effective_git.get('headSha')}"
            effective_git["diff"] = effective_git["commitDiff"]
        combined_instructions = "\n".join(
            part for part in (loop.get("instructions") or "", (extra_instructions or "").strip()) if part
        )
        next_round = loop["currentRound"] + 1
        now = time.time()
        # In confirm mode, or if auto hit max_rounds guardrail, pause and ask human before forwarding
        hit_max = loop["mode"] == "auto" and loop["currentRound"] >= loop["maxRounds"]
        if not force and (loop["mode"] != "auto" or hit_max):
            reason_text = (
                f"已达最大自动轮次上限（{loop['currentRound']}/{loop['maxRounds']}），已暂停等待你确认移交或重置轮次"
                if hit_max
                else f"上游 {builder['harness']} 已完成，待你确认是否接力移交给 {downstream['harness']}"
            )
            pending_payload = {
                "verdict": "HANDOFF_READY",
                "builderSummary": builder_reply[:1200],
                "instructions": combined_instructions,
                "builderCursor": builder_cursor,
                "diffHash": effective_git.get("diffHash", ""),
                "blockers": [reason_text],
            }
            with _DB_LOCK, _connect() as conn:
                conn.execute(
                    """
                    UPDATE supervision_loops
                    SET state = 'awaiting_human', builder_session_id = ?, reviewer_session_id = ?,
                        pending_review_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (live_builder_sid, live_down_sid, json.dumps(pending_payload, ensure_ascii=False), now, loop_id),
                )
                row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
            return {"success": True, "awaitingHuman": True, "loop": _row_to_loop(row)}

        prompt = build_handoff_prompt(
            loop_name=loop["name"],
            round_num=next_round,
            upstream_harness=builder["harness"],
            upstream_reply=builder_reply,
            git_ctx=effective_git,
            instructions=combined_instructions,
            cwd=loop["cwd"],
            user_prompt=builder_user_prompt,
        )
        sent = send_agent_message(live_down_sid, prompt, downstream["harness"])
        if not sent.get("success"):
            return {"success": False, "error": str(sent.get("error") or "Failed to handoff to downstream")}
        rounds = list(loop["rounds"])
        rounds.append({
            "round": next_round,
            "startedAt": now,
            "completedAt": now,
            "diffHash": effective_git.get("diffHash", ""),
            "diffStatus": effective_git.get("status", "")[:600],
            "builderSummary": builder_reply[:600],
            "verdict": "HANDED_OFF",
            "reviewExcerpt": f"已移交给 {downstream['harness']} 执行" + (f"：{combined_instructions[:200]}" if combined_instructions else ""),
        })
        with _DB_LOCK, _connect() as conn:
            conn.execute(
                """
                UPDATE supervision_loops
                SET state = 'watching', current_round = ?, last_diff_hash = ?,
                    builder_session_id = ?, reviewer_session_id = ?,
                    last_builder_cursor = ?, pending_review_json = '{}',
                    rounds_json = ?, recheck_pending = 0, updated_at = ?
                WHERE id = ?
                """,
                (next_round, handoff_fp or effective_git.get("diffHash", ""), live_builder_sid, live_down_sid, builder_cursor, json.dumps(rounds, ensure_ascii=False), now, loop_id),
            )
            row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
        return {"success": True, "handedOff": True, "loop": _row_to_loop(row)}

    git_ctx = collect_git_context(loop["cwd"])
    commit_advanced = bool(
        not git_ctx.get("hasChanges")
        and git_ctx.get("headSha")
        and loop.get("lastDiffHash")
        and git_ctx.get("diffHash")
        and git_ctx.get("diffHash") != loop.get("lastDiffHash")
    )
    if not force and loop["requireDiff"] and not git_ctx.get("hasChanges") and not commit_advanced:
        return {"success": True, "skipped": True, "reason": "no_diff", "loop": loop}
    if not force and git_ctx.get("diffHash") and git_ctx["diffHash"] == loop["lastDiffHash"]:
        if loop["state"] == "approved":
            if loop["requireDiff"]:
                return {"success": True, "skipped": True, "reason": "already_approved", "loop": loop}
        else:
            now = time.time()
            with _DB_LOCK, _connect() as conn:
                conn.execute(
                    "UPDATE supervision_loops SET state = 'awaiting_human', pending_review_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps({"verdict": "STALLED", "reason": "diff_unchanged", "blockers": ["连续两轮代码 diff 无变化，已自动暂停等待人工介入"]}, ensure_ascii=False), now, loop_id),
                )
                row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
            return {"success": True, "stalled": True, "loop": _row_to_loop(row)}

    effective_git = dict(git_ctx)
    if not effective_git.get("hasChanges") and effective_git.get("commitDiff"):
        effective_git["status"] = f"[Committed] {effective_git.get('commitStatus') or effective_git.get('headSha')}"
        effective_git["diff"] = effective_git["commitDiff"]

    builder = loop["builder"]
    reviewer = loop["reviewer"]
    live_builder_sid = _resolve_live_anchor_sid(
        builder["sessionId"], builder["harness"], builder.get("tmuxPaneId", ""), builder.get("tmuxSession", ""),
    )
    live_reviewer_sid = _resolve_live_anchor_sid(
        reviewer["sessionId"], reviewer["harness"], reviewer.get("tmuxPaneId", ""), reviewer.get("tmuxSession", ""),
    )
    builder_cursor, builder_user_prompt, builder_reply = _session_turn_snapshot(live_builder_sid, builder["harness"])
    reviewer_cursor, _ = _session_history_snapshot(live_reviewer_sid, reviewer["harness"])
    next_round = 1 if loop["state"] == "approved" else (loop["currentRound"] + 1)
    combined_instructions = "\n".join(
        part for part in (loop.get("instructions") or "", (extra_instructions or "").strip()) if part
    )
    prompt = build_review_prompt(
        loop_name=loop["name"],
        round_num=next_round,
        max_rounds=loop["maxRounds"],
        builder_harness=builder["harness"],
        builder_reply=builder_reply,
        git_ctx=effective_git,
        instructions=combined_instructions,
        cwd=loop["cwd"],
        user_prompt=builder_user_prompt,
    )
    sent = send_agent_message(live_reviewer_sid, prompt, reviewer["harness"])
    if not sent.get("success"):
        return {"success": False, "error": str(sent.get("error") or "Failed to send to reviewer")}

    now = time.time()
    rounds = list(loop["rounds"])
    rounds.append({
        "round": next_round,
        "startedAt": now,
        "diffHash": effective_git["diffHash"],
        "diffStatus": effective_git["status"][:600],
        "builderSummary": builder_reply[:600],
        "verdict": "REVIEWING",
    })
    with _DB_LOCK, _connect() as conn:
        conn.execute(
            """
            UPDATE supervision_loops
            SET state = 'reviewing', current_round = ?, last_diff_hash = ?,
                builder_session_id = ?, reviewer_session_id = ?,
                last_builder_cursor = ?, last_reviewer_cursor = ?,
                pending_review_json = '{}', rounds_json = ?, recheck_pending = 0, updated_at = ?
            WHERE id = ?
            """,
            (next_round, git_ctx["diffHash"], live_builder_sid, live_reviewer_sid, builder_cursor, reviewer_cursor, json.dumps(rounds, ensure_ascii=False), now, loop_id),
        )
        row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
    return {"success": True, "loop": _row_to_loop(row)}


def trigger_loop_review(user, loop_id: str, extra_instructions: str = "") -> dict[str, Any]:
    loop = get_supervision_loop(user, loop_id)
    if not loop:
        return {"success": False, "error": "Loop not found"}
    return _dispatch_review_for_loop(loop_id, force=True, extra_instructions=extra_instructions)


def loop_action(user, loop_id: str, action: str, *, mode: str = "", feedback: str = "", instructions: str = "", cwd: str = "") -> dict[str, Any]:
    from ..agents.control import send_agent_message

    loop = get_supervision_loop(user, loop_id)
    if not loop:
        return {"success": False, "error": "Loop not found"}
    now = time.time()
    act = (action or "").strip().lower()

    if act == "pause":
        new_state = "paused"
    elif act == "resume":
        new_state = "watching"
    elif act == "stop":
        new_state = "stopped"
    elif act == "approve":
        with _DB_LOCK, _connect() as conn:
            conn.execute(
                "UPDATE supervision_loops SET state = 'approved', pending_review_json = '{}', recheck_pending = 0, updated_at = ? WHERE id = ?",
                (now, loop_id),
            )
            row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
        return {"success": True, "loop": _row_to_loop(row)}
    elif act == "set_instructions":
        with _DB_LOCK, _connect() as conn:
            conn.execute(
                "UPDATE supervision_loops SET instructions = ?, updated_at = ? WHERE id = ?",
                ((instructions or "").strip(), now, loop_id),
            )
            row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
        return {"success": True, "loop": _row_to_loop(row)}
    elif act == "set_cwd":
        new_cwd = os.path.abspath(os.path.expanduser((cwd or "").strip())) if (cwd or "").strip() else ""
        if not new_cwd or not os.path.isdir(new_cwd):
            return {"success": False, "error": f"Directory not found: {cwd}"}
        pending = loop.get("pendingReview") or {}
        next_state = "watching" if (loop["state"] == "awaiting_human" and pending.get("verdict") == "STALLED") else loop["state"]
        next_pending = "{}" if next_state != loop["state"] else json.dumps(pending, ensure_ascii=False)
        with _DB_LOCK, _connect() as conn:
            conn.execute(
                "UPDATE supervision_loops SET cwd = ?, last_diff_hash = '', recheck_pending = 0, state = ?, pending_review_json = ?, updated_at = ? WHERE id = ?",
                (new_cwd, next_state, next_pending, now, loop_id),
            )
            row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
        return {"success": True, "loop": _row_to_loop(row)}
    elif act == "set_mode":
        if mode not in _VALID_MODES:
            return {"success": False, "error": "mode must be 'auto' or 'confirm'"}
        with _DB_LOCK, _connect() as conn:
            conn.execute(
                "UPDATE supervision_loops SET mode = ?, updated_at = ? WHERE id = ?",
                (mode, now, loop_id),
            )
            row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
        return {"success": True, "loop": _row_to_loop(row)}
    elif act == "forward":
        if loop.get("edgeType") != "handoff":
            return {"success": False, "error": "forward is only valid for handoff edges"}
        return _dispatch_review_for_loop(loop_id, force=True, extra_instructions=feedback)
    elif act == "send_back":
        pending = loop.get("pendingReview") or {}
        if not pending and not feedback.strip():
            return {"success": False, "error": "No pending review challenge to send back"}
        challenge = build_challenge_prompt(
            reviewer_harness=loop["reviewer"]["harness"],
            round_num=max(1, loop["currentRound"]),
            parsed_verdict=pending,
            extra_feedback=feedback,
        )
        live_builder_sid = _resolve_live_anchor_sid(
            loop["builder"]["sessionId"],
            loop["builder"]["harness"],
            loop["builder"].get("tmuxPaneId", ""),
            loop["builder"].get("tmuxSession", ""),
        )
        sent = send_agent_message(live_builder_sid, challenge, loop["builder"]["harness"])
        if not sent.get("success"):
            return {"success": False, "error": str(sent.get("error") or "Failed to send challenge to builder")}
        with _DB_LOCK, _connect() as conn:
            conn.execute(
                "UPDATE supervision_loops SET state = 'watching', builder_session_id = ?, pending_review_json = '{}', recheck_pending = 0, updated_at = ? WHERE id = ?",
                (live_builder_sid, now, loop_id),
            )
            row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
        return {"success": True, "loop": _row_to_loop(row)}
    elif act == "reset_rounds":
        with _DB_LOCK, _connect() as conn:
            conn.execute(
                "UPDATE supervision_loops SET current_round = 0, state = 'watching', last_diff_hash = '', pending_review_json = '{}', recheck_pending = 0, updated_at = ? WHERE id = ?",
                (now, loop_id),
            )
            row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
        return {"success": True, "loop": _row_to_loop(row)}
    elif act == "delete":
        with _DB_LOCK, _connect() as conn:
            conn.execute("DELETE FROM supervision_loops WHERE id = ?", (loop_id,))
        return {"success": True, "deleted": True, "loopId": loop_id}
    else:
        return {"success": False, "error": f"Unsupported action: {action}"}

    with _DB_LOCK, _connect() as conn:
        conn.execute(
            "UPDATE supervision_loops SET state = ?, updated_at = ? WHERE id = ?",
            (new_state, now, loop_id),
        )
        row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop_id,)).fetchone()
    return {"success": True, "loop": _row_to_loop(row)}
