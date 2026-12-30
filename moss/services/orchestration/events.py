"""Event-driven state transitions and the orchestrator event loop."""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

from ...event_bus import event_bus
from .store import _DB_LOCK, _connect, _row_to_delegation, _row_to_loop, logger
from .context import _session_history_snapshot, collect_git_context
from .prompts import build_challenge_prompt, parse_review_verdict
from .targets import _anchor_matches
from .actions import _dispatch_review_for_loop


# ── Event-Driven State Transitions ───────────────────────────────────────────


async def handle_event(event: dict[str, Any]) -> None:
    """Process one event_bus notification for active delegations and supervision loops."""
    ev_type = str(event.get("type") or "")
    if ev_type not in {"session.completed", "session.waiting"}:
        return
    ev_sid = str(event.get("localSessionId") or event.get("sessionId") or "")
    ev_tmux = str(event.get("tmuxSession") or "")
    ev_pane = str(event.get("tmuxPaneId") or "")
    if not ev_sid and not ev_tmux:
        return

    # 1. Handle running delegations
    with _DB_LOCK, _connect() as conn:
        del_rows = conn.execute(
            "SELECT * FROM delegations WHERE status IN ('running', 'waiting_approval')"
        ).fetchall()
    for row in del_rows:
        d = _row_to_delegation(row)
        if not _anchor_matches(
            expected_sid=d["childSessionId"],
            expected_pane=d["childPaneId"],
            expected_tmux=d["childTmux"],
            event_sid=ev_sid,
            event_tmux=ev_tmux,
            event_pane=ev_pane,
        ):
            continue
        if ev_type == "session.waiting":
            with _DB_LOCK, _connect() as conn:
                conn.execute(
                    "UPDATE delegations SET status = 'waiting_approval', updated_at = ? WHERE id = ?",
                    (time.time(), d["id"]),
                )
            continue
        # Child completed: extract reply and optionally auto-report back
        _, reply = await asyncio.to_thread(_session_history_snapshot, ev_sid or d["childSessionId"], d["childHarness"])
        now = time.time()
        with _DB_LOCK, _connect() as conn:
            conn.execute(
                """
                UPDATE delegations
                SET status = 'completed', child_session_id = ?, result_summary = ?,
                    updated_at = ?, completed_at = ?
                WHERE id = ?
                """,
                (ev_sid or d["childSessionId"], reply[:4000], now, now, d["id"]),
            )
        if d["autoReportBack"] and reply:
            from ..agents.control import send_agent_message

            report = f"[MOSS Delegation #{d['childHarness']} 完成]\n{reply[:3500]}"
            await asyncio.to_thread(send_agent_message, d["parentSessionId"], report, d["parentHarness"])
        await event_bus.publish({
            "type": "orchestrator.delegation_completed",
            "delegationId": d["id"],
            "sessionId": d["parentSessionId"],
            "localSessionId": d["parentSessionId"],
            "harness": d["parentHarness"],
            "cwdShort": os.path.basename(d["cwd"]),
            "ownerUserId": d["ownerUserId"],
            "ownerUsername": d["ownerUsername"],
            "summary": reply[:200],
        })

    # 2. Handle active supervision loops (keep watching after APPROVE for subsequent tasks)
    with _DB_LOCK, _connect() as conn:
        loop_rows = conn.execute(
            "SELECT * FROM supervision_loops WHERE state IN ('watching', 'approved', 'reviewing')"
        ).fetchall()
    for row in loop_rows:
        loop = _row_to_loop(row)
        builder = loop["builder"]
        reviewer = loop["reviewer"]

        # Upgrade pending tmux:* ID to real UUID when discovered
        if loop["state"] in ("watching", "approved") and _anchor_matches(
            expected_sid=builder["sessionId"],
            expected_pane=builder["tmuxPaneId"],
            expected_tmux=builder["tmuxSession"],
            event_sid=ev_sid,
            event_tmux=ev_tmux,
            event_pane=ev_pane,
        ):
            if ev_sid and builder["sessionId"].startswith("tmux:") and not ev_sid.startswith("tmux:"):
                with _DB_LOCK, _connect() as conn:
                    conn.execute(
                        "UPDATE supervision_loops SET builder_session_id = ?, updated_at = ? WHERE id = ?",
                        (ev_sid, time.time(), loop["id"]),
                    )
            if ev_type == "session.completed":
                res = await asyncio.to_thread(_dispatch_review_for_loop, loop["id"], force=False)
                if res.get("stalled"):
                    await event_bus.publish({
                        "type": "orchestrator.review_attention",
                        "loopId": loop["id"],
                        "sessionId": builder["sessionId"],
                        "localSessionId": builder["sessionId"],
                        "harness": builder["harness"],
                        "cwdShort": os.path.basename(loop["cwd"]),
                        "ownerUserId": loop["ownerUserId"],
                        "ownerUsername": loop["ownerUsername"],
                        "summary": f"{loop['name']}：连续两轮 diff 无变化，已暂停等待确认",
                    })
                elif res.get("awaitingHuman"):
                    await event_bus.publish({
                        "type": "orchestrator.review_attention",
                        "loopId": loop["id"],
                        "sessionId": builder["sessionId"],
                        "localSessionId": builder["sessionId"],
                        "harness": builder["harness"],
                        "cwdShort": os.path.basename(loop["cwd"]),
                        "ownerUserId": loop["ownerUserId"],
                        "ownerUsername": loop["ownerUsername"],
                        "summary": f"{loop['name']}：上游 {builder['harness']} 已完成，待确认移交给 {reviewer['harness']}",
                    })
                elif res.get("handedOff"):
                    await event_bus.publish({
                        "type": "orchestrator.review_approved",
                        "loopId": loop["id"],
                        "sessionId": reviewer["sessionId"],
                        "localSessionId": reviewer["sessionId"],
                        "harness": reviewer["harness"],
                        "cwdShort": os.path.basename(loop["cwd"]),
                        "ownerUserId": loop["ownerUserId"],
                        "ownerUsername": loop["ownerUsername"],
                        "summary": f"{loop['name']}：已自动接力移交给 {reviewer['harness']}",
                    })
            continue

        if loop["state"] == "reviewing" and _anchor_matches(
            expected_sid=builder["sessionId"],
            expected_pane=builder["tmuxPaneId"],
            expected_tmux=builder["tmuxSession"],
            event_sid=ev_sid,
            event_tmux=ev_tmux,
            event_pane=ev_pane,
        ):
            if ev_type == "session.completed":
                with _DB_LOCK, _connect() as conn:
                    conn.execute(
                        "UPDATE supervision_loops SET recheck_pending = 1, updated_at = ? WHERE id = ?",
                        (time.time(), loop["id"]),
                    )
            continue

        if loop["state"] == "reviewing" and _anchor_matches(
            expected_sid=reviewer["sessionId"],
            expected_pane=reviewer["tmuxPaneId"],
            expected_tmux=reviewer["tmuxSession"],
            event_sid=ev_sid,
            event_tmux=ev_tmux,
            event_pane=ev_pane,
        ):
            if ev_sid and reviewer["sessionId"].startswith("tmux:") and not ev_sid.startswith("tmux:"):
                with _DB_LOCK, _connect() as conn:
                    conn.execute(
                        "UPDATE supervision_loops SET reviewer_session_id = ?, updated_at = ? WHERE id = ?",
                        (ev_sid, time.time(), loop["id"]),
                    )
            if ev_type != "session.completed":
                continue
            _, rev_reply = await asyncio.to_thread(_session_history_snapshot, ev_sid or reviewer["sessionId"], reviewer["harness"])
            parsed = parse_review_verdict(rev_reply)
            now = time.time()

            # Re-read fresh loop state under lock after async snapshot to avoid stale recheck_pending race
            with _DB_LOCK, _connect() as conn:
                fresh_row = conn.execute("SELECT * FROM supervision_loops WHERE id = ?", (loop["id"],)).fetchone()
            if not fresh_row:
                continue
            loop = _row_to_loop(fresh_row)
            if loop["state"] != "reviewing":
                continue
            rounds = list(loop["rounds"])

            # Coalesced recheck: if builder finished newer edits during this review and the diff changed,
            # mark this review STALE (avoid false approve or stale blockers) and re-review latest diff.
            if loop.get("recheckPending"):
                latest_git = await asyncio.to_thread(collect_git_context, loop["cwd"])
                diff_changed = bool(latest_git.get("diffHash", "")) and latest_git.get("diffHash", "") != (loop.get("lastDiffHash") or "")
                if diff_changed:
                    if rounds:
                        rounds[-1].update({
                            "completedAt": now,
                            "verdict": "STALE",
                            "originalVerdict": parsed["verdict"],
                            "staleReason": "changes_reverted_during_review" if (loop["requireDiff"] and not latest_git.get("hasChanges")) else "builder_updated_during_review",
                            "blockers": parsed["blockers"],
                            "warnings": parsed["warnings"],
                            "reviewExcerpt": rev_reply[:800],
                        })
                    with _DB_LOCK, _connect() as conn:
                        conn.execute(
                            "UPDATE supervision_loops SET state = 'watching', recheck_pending = 0, pending_review_json = '{}', rounds_json = ?, updated_at = ? WHERE id = ?",
                            (json.dumps(rounds, ensure_ascii=False), now, loop["id"]),
                        )
                    if not loop["requireDiff"] or latest_git.get("hasChanges") or latest_git.get("headSha"):
                        await asyncio.to_thread(_dispatch_review_for_loop, loop["id"], force=False)
                    else:
                        with _DB_LOCK, _connect() as conn:
                            conn.execute(
                                "UPDATE supervision_loops SET last_diff_hash = '', updated_at = ? WHERE id = ?",
                                (time.time(), loop["id"]),
                            )
                    continue
                # Builder finished without changing git diff -> clear flag and proceed normally
                with _DB_LOCK, _connect() as conn:
                    conn.execute(
                        "UPDATE supervision_loops SET recheck_pending = 0, updated_at = ? WHERE id = ?",
                        (now, loop["id"]),
                    )

            if rounds:
                rounds[-1].update({
                    "completedAt": now,
                    "verdict": parsed["verdict"],
                    "blockers": parsed["blockers"],
                    "warnings": parsed["warnings"],
                    "reviewExcerpt": rev_reply[:800],
                })
            if parsed["verdict"] == "APPROVE":
                with _DB_LOCK, _connect() as conn:
                    cur = conn.execute(
                        "UPDATE supervision_loops SET state = 'approved', pending_review_json = '{}', rounds_json = ?, updated_at = ? WHERE id = ? AND state = 'reviewing' AND recheck_pending = 0",
                        (json.dumps(rounds, ensure_ascii=False), now, loop["id"]),
                    )
                if cur.rowcount == 0:
                    continue
                await event_bus.publish({
                    "type": "orchestrator.review_approved",
                    "loopId": loop["id"],
                    "sessionId": builder["sessionId"],
                    "localSessionId": builder["sessionId"],
                    "harness": builder["harness"],
                    "cwdShort": os.path.basename(loop["cwd"]),
                    "ownerUserId": loop["ownerUserId"],
                    "ownerUsername": loop["ownerUsername"],
                    "summary": f"{reviewer['harness']} 审查通过（Round {loop['currentRound']}）",
                })
            elif parsed["verdict"] == "REQUEST_CHANGES" and loop["mode"] == "auto" and loop["currentRound"] < loop["maxRounds"]:
                from ..agents.control import send_agent_message

                challenge = build_challenge_prompt(
                    reviewer_harness=reviewer["harness"],
                    round_num=loop["currentRound"],
                    parsed_verdict=parsed,
                )
                sent = await asyncio.to_thread(send_agent_message, builder["sessionId"], challenge, builder["harness"])
                next_state = "watching" if sent.get("success") else "awaiting_human"
                pending_json = "{}" if sent.get("success") else json.dumps(parsed, ensure_ascii=False)
                with _DB_LOCK, _connect() as conn:
                    conn.execute(
                        "UPDATE supervision_loops SET state = ?, pending_review_json = ?, rounds_json = ?, updated_at = ? WHERE id = ?",
                        (next_state, pending_json, json.dumps(rounds, ensure_ascii=False), now, loop["id"]),
                    )
            else:
                # Confirm mode, max_rounds reached, or uncertain verdict -> notify human
                with _DB_LOCK, _connect() as conn:
                    conn.execute(
                        "UPDATE supervision_loops SET state = 'awaiting_human', pending_review_json = ?, rounds_json = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(parsed, ensure_ascii=False), json.dumps(rounds, ensure_ascii=False), now, loop["id"]),
                    )
                first_blocker = (parsed["blockers"][0] if parsed["blockers"] else "审查提出质疑，请确认是否发回修复")[:160]
                await event_bus.publish({
                    "type": "orchestrator.review_attention",
                    "loopId": loop["id"],
                    "sessionId": builder["sessionId"],
                    "localSessionId": builder["sessionId"],
                    "harness": builder["harness"],
                    "cwdShort": os.path.basename(loop["cwd"]),
                    "ownerUserId": loop["ownerUserId"],
                    "ownerUsername": loop["ownerUsername"],
                    "summary": f"{reviewer['harness']} 提出质疑：{first_blocker}",
                })


async def orchestrator_event_loop() -> None:
    """Background loop subscribed to event_bus."""
    from ..council.polling import handle_council_event, poll_active_councils

    queue = await event_bus.subscribe(replay_since=time.time(), max_queue=400)
    last_council_poll = time.monotonic()
    try:
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=6.0)
            except asyncio.TimeoutError:
                last_council_poll = time.monotonic()
                try:
                    await poll_active_councils()
                except Exception:  # noqa: BLE001
                    logger.warning("Merge council periodic poll failed", exc_info=True)
                continue
            try:
                await handle_event(event)
            except Exception:  # noqa: BLE001
                logger.warning("Orchestrator event handling failed", exc_info=True)
            try:
                await handle_council_event(event)
            except Exception:  # noqa: BLE001
                logger.warning("Merge council event handling failed", exc_info=True)
            # Also run safety-net poll periodically even when event_bus is busy with other events
            if time.monotonic() - last_council_poll >= 6.0:
                last_council_poll = time.monotonic()
                try:
                    await poll_active_councils()
                except Exception:  # noqa: BLE001
                    logger.warning("Merge council periodic poll failed", exc_info=True)
    finally:
        await event_bus.unsubscribe(queue)
