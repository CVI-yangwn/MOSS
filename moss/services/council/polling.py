"""Reply polling and event-driven advancement of active councils."""

from __future__ import annotations

import asyncio
from typing import Any

from ...event_bus import event_bus
from ..orchestrator import _DB_LOCK, _connect
from .store import (
    _ACTIVE_COUNCIL_STATES,
    _TERMINAL_COUNCIL_STATES,
    _ensure_tables,
    _expected_tag_for_state,
    _extract_last_assistant_reply,
    _get_council_lock,
)
from .crud import _load_council_raw
from .replies import _matches_target, _process_mediator_reply, _process_member_reply


def _poll_council_replies_sync(council_id: str, *, require_tag: bool = False) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    bus_events: list[dict[str, Any]] = []
    with _get_council_lock(council_id):
        council = _load_council_raw(council_id)
        if not council or council["state"] in _TERMINAL_COUNCIL_STATES:
            return council, bus_events
        state = council["state"]
        expected_tag = _expected_tag_for_state(state)
        pending_meta = council.get("pendingMembers") or {}
        if state in {"planning", "synthesizing", "merging"}:
            med = council.get("mediator") or {}
            if not med.get("sessionId"):
                return council, bus_events
            prev_fp = str(pending_meta.get("_mediator_reply_fp") or "")
            reply, cur = _extract_last_assistant_reply(
                med["sessionId"],
                med["harness"],
                council["mediatorCursor"],
                prev_fp=prev_fp,
                expected_tag=expected_tag,
                require_tag=require_tag,
            )
            if reply:
                updated, evs = _process_mediator_reply(council, reply, cur)
                return updated, evs
        elif state in {"debating_stances", "challenging", "consulting", "verifying_merge"}:
            for mid, p_info in list(pending_meta.items()):
                if not isinstance(p_info, dict):
                    continue
                reply, cur = _extract_last_assistant_reply(
                    p_info["sessionId"],
                    p_info["harness"],
                    int(p_info.get("cursor") or 0),
                    prev_fp=str(p_info.get("replyFp") or ""),
                    expected_tag=expected_tag,
                    require_tag=require_tag and bool(expected_tag),
                )
                if reply:
                    council, evs = _process_member_reply(council, mid, reply, cur)
                    bus_events.extend(evs)
                    if council["state"] not in {"debating_stances", "challenging", "consulting", "verifying_merge"}:
                        break
        return council, bus_events


async def poll_active_councils() -> None:
    """Periodic safety-net poller for active councils in case a completion event was missed or raced DB flush."""
    _ensure_tables()
    placeholders = ", ".join("?" for _ in _ACTIVE_COUNCIL_STATES)
    with _DB_LOCK, _connect() as conn:
        rows = conn.execute(
            f"SELECT id FROM merge_councils WHERE state IN ({placeholders})",
            _ACTIVE_COUNCIL_STATES,
        ).fetchall()
    for row in rows:
        cid = str(row["id"])
        _, bus_events = await asyncio.to_thread(_poll_council_replies_sync, cid, require_tag=True)
        for ev in bus_events:
            await event_bus.publish(ev)


async def handle_council_event(event: dict[str, Any]) -> None:
    """React to session.completed events for all active Merge Councils."""
    if event.get("type") != "session.completed":
        return
    sid = str(event.get("localSessionId") or event.get("sessionId") or "")
    harness = str(event.get("harness") or "")
    pane_id = str(event.get("tmuxPaneId") or "")
    if not sid and not pane_id:
        return

    _ensure_tables()
    placeholders = ", ".join("?" for _ in _ACTIVE_COUNCIL_STATES)
    with _DB_LOCK, _connect() as conn:
        rows = conn.execute(
            f"SELECT id FROM merge_councils WHERE state IN ({placeholders})",
            _ACTIVE_COUNCIL_STATES,
        ).fetchall()

    for row in rows:
        cid = str(row["id"])

        def _handle_one() -> list[dict[str, Any]]:
            with _get_council_lock(cid):
                council = _load_council_raw(cid)
                if not council or council["state"] in _TERMINAL_COUNCIL_STATES:
                    return []
                state = council["state"]
                expected_tag = _expected_tag_for_state(state)
                pending_meta = council.get("pendingMembers") or {}

                if state in {"planning", "synthesizing", "merging"}:
                    med = council.get("mediator") or {}
                    if not _matches_target(med, sid, harness, pane_id):
                        return []
                    live_sid = sid or str(med.get("sessionId") or "")
                    reply, cur = _extract_last_assistant_reply(
                        live_sid,
                        str(med.get("harness") or harness),
                        int(council["mediatorCursor"]),
                        prev_fp=str(pending_meta.get("_mediator_reply_fp") or ""),
                        expected_tag=expected_tag,
                    )
                    if not reply:
                        return []
                    _, evs = _process_mediator_reply(council, reply, cur)
                    return evs

                if state in {"debating_stances", "challenging", "consulting", "verifying_merge"}:
                    matched_mid = ""
                    matched_info: dict[str, Any] = {}
                    for mid, p_info in pending_meta.items():
                        if isinstance(p_info, dict) and _matches_target(p_info, sid, harness, pane_id):
                            matched_mid = mid
                            matched_info = p_info
                            break
                    if not matched_mid:
                        return []
                    live_sid = sid or str(matched_info.get("sessionId") or "")
                    reply, cur = _extract_last_assistant_reply(
                        live_sid,
                        str(matched_info.get("harness") or harness),
                        int(matched_info.get("cursor") or 0),
                        prev_fp=str(matched_info.get("replyFp") or ""),
                        expected_tag=expected_tag,
                    )
                    if not reply:
                        return []
                    _, evs = _process_member_reply(council, matched_mid, reply, cur)
                    return evs
                return []

        bus_events = await asyncio.to_thread(_handle_one)
        for ev in bus_events:
            await event_bus.publish(ev)
