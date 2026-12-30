"""Agent session history reads, turn listing and exports."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

from ...agent_bridge import default_registry
from .discovery import (
    _DISCOVERY_CACHE_LOCK,
    _SESSION_ID_CACHE,
    _persist_history_identities,
    get_agent_session,
)


def get_agent_history_from_meta(meta: dict, limit: int = 200, offset: int = 0) -> dict:
    """Parse history from an already resolved identity without rediscovery."""
    session_id = str(meta.get("sessionId") or "")
    harness = str(meta.get("harness") or meta.get("kind") or "")
    cwd = str(meta.get("cwd") or "")
    jsonl_path = str(meta.get("jsonlPath") or "")
    messages: list[dict] | None = None
    if harness == "claude" and session_id:
        from .. import claude_headless
        if claude_headless.is_headless_session(session_id):
            messages = claude_headless.parse_headless_history(session_id, limit, offset)
        else:
            from ...sessions.claude_history import parse_history
            messages = parse_history(session_id, cwd, limit, offset)
    elif harness == "agy":
        from ...agent_bridge.agy import _record_messages
        from ...agent_bridge.base import AgentSessionHistory
        all_messages = _record_messages(jsonl_path, session_id)
        end = max(0, len(all_messages) - max(0, offset))
        start = max(0, end - limit) if limit > 0 else 0
        return AgentSessionHistory(session_id, harness, cwd, all_messages[start:end], start > 0).public()
    elif harness == "hermes":
        from ...agent_bridge.hermes import _record_messages, default_hermes_home
        from ...agent_bridge.base import AgentSessionHistory
        db_path = str(meta.get("hermesDbPath") or jsonl_path or (default_hermes_home() / "state.db"))
        all_messages = _record_messages(db_path, session_id)
        end = max(0, len(all_messages) - max(0, offset))
        start = max(0, end - limit) if limit > 0 else 0
        return AgentSessionHistory(session_id, harness, cwd, all_messages[start:end], start > 0).public()
    elif harness == "codex":
        tmux_name = str(meta.get("tmuxSession") or meta.get("inTmux") or "")
        if not tmux_name and session_id.startswith("tmux:"):
            tmux_name = session_id[5:]
        if session_id.startswith("tmux:"):
            # A placeholder has no durable history identity. Its cached path
            # may belong to the thread that occupied the pane before /new.
            jsonl_path = ""
        # For a tmux-addressed codex session the cached jsonlPath can be a stale
        # first rollout: a later /new creates a new file while the old one still
        # exists, so an `isfile` check passes and the UI shows the previous
        # conversation forever. Re-resolve live from the pane FDs on every call
        # for tmux ids; otherwise only rebind when the path is missing.
        if tmux_name and (session_id.startswith("tmux:") or not jsonl_path or not os.path.isfile(jsonl_path)):
            # Rebind using only this pane's process FDs, never cwd-based discovery.
            from ...agent_bridge.harnesses.codex import CodexHarness
            linked = CodexHarness._linked_jsonl_session_for_tmux(tmux_name, exact=True)
            linked_path = str((linked or {}).get("jsonlPath") or "")
            if linked_path and os.path.isfile(linked_path):
                jsonl_path = linked_path
                meta = {**meta, **linked, "harness": "codex"}
                if not session_id.startswith("tmux:"):
                    with _DISCOVERY_CACHE_LOCK:
                        _SESSION_ID_CACHE[(harness, session_id)] = meta
                    _persist_history_identities([meta])
        if jsonl_path and os.path.isfile(jsonl_path):
            from ...sessions.codex_history import parse_codex_history
            messages = parse_codex_history(jsonl_path, limit, offset)
        elif meta.get("alive") and tmux_name:
            # Codex writes its rollout with the first message: a window that has
            # not had one yet is an empty conversation, not a warming index.
            messages = []
    if messages is None:
        return {
            "success": False,
            "error": "History index is still warming; retry shortly",
            "retryable": True,
        }
    return {
        "success": True,
        "sessionId": session_id,
        "harness": harness,
        "kind": harness,
        "cwd": cwd,
        "messages": messages,
        "hasMore": len(messages) == limit,
    }


def get_agent_history(session_id: str, limit: int = 200, offset: int = 0, harness: str | None = None) -> dict:
    result = default_registry.history(session_id, harness, limit, offset)
    if not result:
        return {"success": False, "error": "Session not found"}
    return result


def _message_text(message: dict, compact: bool = False) -> str:
    content = message.get("content")
    if isinstance(content, str):
        chunks = [content]
    elif isinstance(content, list):
        chunks = [str(item) for item in content if item]
    elif isinstance(content, dict):
        chunks = [json.dumps(content, ensure_ascii=False, indent=None if compact else 2)]
    else:
        chunks = []

    for part in message.get("parts") or []:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type == "text" and part.get("text"):
            chunks.append(str(part.get("text")))
        elif not compact and part_type in {"tool_use", "tool_result", "thinking"}:
            label = part.get("name") or part_type
            payload = part.get("inputSummary") or part.get("text") or part.get("content") or part.get("input") or part
            if isinstance(payload, (dict, list)):
                payload = json.dumps(payload, ensure_ascii=False, indent=2)
            chunks.append(f"[{label}]\n{payload}")

    text = "\n".join(chunk.strip() for chunk in chunks if str(chunk).strip()).strip()
    if compact:
        text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def _history_to_markdown(
    meta: dict,
    messages: list[dict],
    compact: bool = False,
    start_turn: int | None = None,
    end_turn: int | None = None,
) -> str:
    title = meta.get("_customName") or meta.get("cwdShort") or meta.get("title") or meta.get("sessionId", "")
    lines = [
        f"# MOSS Session Export: {title}",
        "",
        f"- Session: `{meta.get('sessionId', '')}`",
        f"- Harness: `{meta.get('harness') or meta.get('kind') or ''}`",
        f"- CWD: `{meta.get('cwd') or ''}`",
        f"- Exported: `{datetime.now(timezone.utc).isoformat()}`",
        f"- Mode: `{'compact' if compact else 'full'}`",
    ]
    if start_turn is not None or end_turn is not None:
        lines.append(f"- Turns: `{start_turn or 1}-{end_turn or start_turn or ''}`")
    lines.extend(["", "## Conversation", ""])
    role_names = {
        "user": "User",
        "assistant": "Assistant",
        "tool_result": "Tool Result",
        "system": "System",
        "system_error": "System Error",
    }
    for message in messages:
        role = str(message.get("role") or "message")
        if compact and role not in {"user", "assistant", "system", "system_error"}:
            continue
        text = _message_text(message, compact=compact)
        if not text:
            continue
        timestamp = message.get("timestamp")
        heading = role_names.get(role, role.replace("_", " ").title())
        lines.append(f"### {heading}" + (f" · {timestamp}" if timestamp else ""))
        lines.append("")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _filter_messages_by_turn(messages: list[dict], start_turn: int | None, end_turn: int | None) -> list[dict]:
    if start_turn is None and end_turn is None:
        return messages
    start = max(1, int(start_turn or 1))
    end = max(start, int(end_turn or start))
    filtered = []
    current_turn = 0
    for message in messages:
        if str(message.get("role") or "") == "user":
            current_turn += 1
        if current_turn and start <= current_turn <= end:
            filtered.append(message)
    return filtered


def export_agent_history(
    session_id: str,
    harness: str | None = None,
    export_format: str = "markdown",
    compact: bool = False,
    start_turn: int | None = None,
    end_turn: int | None = None,
) -> dict:
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    history = get_agent_history(session_id, 0, 0, harness or meta.get("harness"))
    if not history.get("success"):
        return history

    messages = _filter_messages_by_turn(history.get("messages") or [], start_turn, end_turn)
    if compact:
        messages = [
            message for message in messages
            if str(message.get("role") or "") in {"user", "assistant", "system", "system_error"}
            and _message_text(message, compact=True)
        ]

    export_format = (export_format or "markdown").lower()
    if export_format == "json":
        content = json.dumps(
            {
                "session": meta,
                "harness": history.get("harness"),
                "compact": compact,
                "turnRange": {"start": start_turn, "end": end_turn} if start_turn or end_turn else None,
                "exportedAt": datetime.now(timezone.utc).isoformat(),
                "messages": messages,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
        extension = "json"
        media_type = "application/json; charset=utf-8"
    else:
        content = _history_to_markdown(meta, messages, compact=compact, start_turn=start_turn, end_turn=end_turn)
        extension = "compact.md" if compact else "md"
        media_type = "text/markdown; charset=utf-8"

    safe_sid = re.sub(r"[^A-Za-z0-9_.-]+", "-", session_id).strip("-") or "session"
    turn_suffix = f".turns-{start_turn or 1}-{end_turn or start_turn}" if start_turn or end_turn else ""
    return {
        "success": True,
        "content": content,
        "filename": f"moss-{safe_sid}{turn_suffix}.{extension}",
        "mediaType": media_type,
        "messageCount": len(messages),
        "compact": compact,
        "turnRange": {"start": start_turn, "end": end_turn} if start_turn or end_turn else None,
    }


def _filter_messages_by_indices(messages: list[dict], indices: set[int]) -> list[dict]:
    """Keep only messages belonging to the given (1-based) user-turn indices."""
    if not indices:
        return messages
    filtered = []
    current_turn = 0
    for message in messages:
        if str(message.get("role") or "") == "user":
            current_turn += 1
        if current_turn in indices:
            filtered.append(message)
    return filtered


def list_agent_turns(session_id: str, harness: str | None = None) -> dict:
    """Return per-turn previews so the UI can offer a turn picker."""
    from ..suixinda_export import normalize_turns, _clip

    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    history = get_agent_history(session_id, 0, 0, harness or meta.get("harness"))
    if not history.get("success"):
        return history
    turns = normalize_turns(history.get("messages") or [])
    out = []
    for turn in turns:
        first_reply = next((s.get("text") for s in turn["steps"] if s.get("kind") == "text" and s.get("text")), "")
        tool_count = sum(1 for s in turn["steps"] if s.get("kind") == "tool")
        out.append({
            "index": turn["index"],
            "user": _clip(turn.get("user") or "", 160),
            "reply": _clip(first_reply or "", 160),
            "stepCount": len(turn["steps"]),
            "toolCount": tool_count,
        })
    return {"success": True, "turns": out, "title": meta.get("title") or meta.get("tmuxSession") or ""}


def export_agent_suixinda(
    session_id: str,
    harness: str | None = None,
    start_turn: int | None = None,
    end_turn: int | None = None,
    turn_indices: list[int] | None = None,
) -> dict:
    """One-shot: turn selection -> redacted replay data -> BOS -> local .js file."""
    from ..suixinda_export import build_suixinda_component

    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    history = get_agent_history(session_id, 0, 0, harness or meta.get("harness"))
    if not history.get("success"):
        return history
    all_messages = history.get("messages") or []
    if turn_indices:
        wanted = {int(i) for i in turn_indices if int(i) > 0}
        messages = _filter_messages_by_indices(all_messages, wanted)
        ordered = sorted(wanted)
        turn_range = {"start": ordered[0], "end": ordered[-1], "indices": ordered} if ordered else None
    else:
        messages = _filter_messages_by_turn(all_messages, start_turn, end_turn)
        turn_range = {"start": start_turn, "end": end_turn} if (start_turn or end_turn) else None
    result = build_suixinda_component(meta, messages, turn_range)
    # The .js lives on the MOSS host filesystem; publish it through the managed
    # file-share sidecar so the user gets an openable/downloadable URL instead of
    # a bare server path.
    if result.get("success") and result.get("componentPath"):
        try:
            from ..file_share import create_file_share

            share = create_file_share(result["componentPath"])
            result["shareUrl"] = share.get("url")
            result["downloadUrl"] = share.get("downloadUrl")
        except Exception as exc:  # noqa: BLE001 - sharing is best-effort
            result["shareError"] = str(exc)
    return result
