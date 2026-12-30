"""Claude Code JSONL transcript parsing, rewind and search."""

import json
import os
import shutil
import threading
import time
import uuid as uuid_mod

from ..paths import ALL_PROJECTS_DIRS, PROJECTS_DIR, SESSIONS_DIR, get_projects_dirs
from .ids import _SESSION_ID_RE, _validate_session_id, cwd_to_slug


_HISTORY_RESULT_CACHE_LOCK = threading.Lock()
_HISTORY_RESULT_CACHE: dict[tuple[str, int, int, int, int], list[dict]] = {}
_HISTORY_RESULT_CACHE_MAX = 128


_CLEAR_MARKER = "<command-name>/clear</command-name>"
_COMPACT_SUMMARY_PREFIX = "This session is being continued from a previous conversation"


def _is_hidden_claude_user_entry(obj: dict, content) -> bool:
    """Return True for synthetic Claude Code JSONL `user` rows that must not render as chat bubbles.

    Auto-compact writes a 10KB+ `type="user"` continuation prompt flagged with
    ``isCompactSummary=True`` / ``isVisibleInTranscriptOnly=True``, and local
    annotations set ``isMeta=True``. Preserve ``/clear`` markers so context
    resets still work.
    """
    if obj.get("isCompactSummary") or obj.get("isVisibleInTranscriptOnly"):
        return True
    if isinstance(content, str):
        if _CLEAR_MARKER in content:
            return False
        if obj.get("isMeta"):
            return True
        if content.lstrip().startswith(_COMPACT_SUMMARY_PREFIX):
            return True
    return False


def _drop_before_clear(messages: list[dict]) -> list[dict]:
    """Claude Code keeps appending to the same JSONL after /clear, so the old
    conversation is still in the file. Start the visible history at the last
    /clear marker (kept, so clients can tell the context was reset)."""
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if m.get("role") == "user" and isinstance(m.get("content"), str) and _CLEAR_MARKER in m["content"]:
            marker = {**m, "content": "/clear — 上下文已清空", "contextReset": True}
            return [marker] + messages[i + 1:]
    return messages


def parse_history(session_id: str, cwd: str, limit: int = 200, offset: int = 0) -> list[dict]:
    """Parse conversation history from JSONL file.

    Uses reverse reading when limit is small relative to file size,
    to avoid parsing the entire file for long sessions.
    """
    jsonl_path = _safe_jsonl_path(session_id, cwd)
    if not jsonl_path or not os.path.exists(jsonl_path):
        return []

    try:
        stat = os.stat(jsonl_path)
        cache_key = (jsonl_path, stat.st_mtime_ns, stat.st_size, limit, offset)
    except OSError:
        return []
    with _HISTORY_RESULT_CACHE_LOCK:
        cached = _HISTORY_RESULT_CACHE.get(cache_key)
        if cached is not None:
            return [dict(message) for message in cached]

    if limit <= 0:
        messages = _drop_before_clear(_parse_history_full(jsonl_path))
        if offset > 0:
            messages = messages[:len(messages) - offset] if offset < len(messages) else []
        with _HISTORY_RESULT_CACHE_LOCK:
            if len(_HISTORY_RESULT_CACHE) >= _HISTORY_RESULT_CACHE_MAX:
                _HISTORY_RESULT_CACHE.pop(next(iter(_HISTORY_RESULT_CACHE)))
            _HISTORY_RESULT_CACHE[cache_key] = [dict(message) for message in messages]
        return messages

    try:
        file_size = os.path.getsize(jsonl_path)
    except OSError:
        return []

    # For large files with small limits, read from the end for speed.
    # Estimate: ~2KB per message pair. Read 3x what we need as safety margin.
    need = limit + offset
    estimated_bytes = need * 6000
    if file_size > 200_000 and estimated_bytes < file_size * 0.6:
        messages = _parse_history_tail(jsonl_path, need)
    else:
        messages = _parse_history_full(jsonl_path)
    messages = _drop_before_clear(messages)

    if offset > 0:
        messages = messages[:len(messages) - offset] if offset < len(messages) else []
    if limit > 0:
        messages = messages[-limit:]

    with _HISTORY_RESULT_CACHE_LOCK:
        if len(_HISTORY_RESULT_CACHE) >= _HISTORY_RESULT_CACHE_MAX:
            _HISTORY_RESULT_CACHE.pop(next(iter(_HISTORY_RESULT_CACHE)))
        _HISTORY_RESULT_CACHE[cache_key] = [dict(message) for message in messages]
    return messages


def _parse_history_tail(jsonl_path: str, need: int) -> list[dict]:
    """Read JSONL from the end, parsing only enough lines to fill `need` messages."""
    chunk_size = need * 6000
    messages = []
    start_pos = 0
    try:
        file_size = os.path.getsize(jsonl_path)
        with open(jsonl_path, "rb") as f:
            start_pos = max(0, file_size - chunk_size)
            f.seek(start_pos)
            if start_pos > 0:
                f.readline()  # discard partial first line
            for raw_line in f:
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                msg = _parse_single_jsonl_entry(line)
                if msg:
                    if isinstance(msg, list):
                        messages.extend(msg)
                    else:
                        messages.append(msg)
    except OSError:
        pass

    if start_pos > 0 and len(messages) < need:
        # Didn't get enough (including 0 when a single >chunk_size attachment or
        # tool_result line sits at EOF): fall back to full parse instead of
        # returning [] and tricking the frontend into clearing the chat view.
        return _parse_history_full(jsonl_path)
    return messages


def _parse_history_full(jsonl_path: str) -> list[dict]:
    """Parse entire JSONL file into messages list."""
    messages = []
    try:
        with open(jsonl_path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                msg = _parse_single_jsonl_entry(line)
                if msg:
                    if isinstance(msg, list):
                        messages.extend(msg)
                    else:
                        messages.append(msg)
    except OSError:
        pass
    return messages


def _user_blocks_message(obj: dict, content: list) -> dict | None:
    """A user prompt stored as content blocks (text + pasted images).

    Claude Code writes a prompt with an attached image as a list of ``text`` and
    ``image`` blocks instead of a plain string. Only ``tool_result`` lists were
    parsed, so every prompt with a screenshot vanished from the chat view.
    """
    if obj.get("isMeta") or obj.get("isCompactSummary") or obj.get("isVisibleInTranscriptOnly"):
        # Claude's own annotation or auto-compact continuation summary, not typed input.
        return None
    texts: list[str] = []
    images: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text":
            texts.append(str(block.get("text") or ""))
        elif block.get("type") == "image":
            src = block.get("source") or {}
            if src.get("type") == "base64" and src.get("data"):
                images.append(f"data:{src.get('media_type', 'image/png')};base64,{src['data']}")
    text = "\n".join(t for t in texts if t)
    if not text and not images:
        return None
    msg = {"role": "user", "content": text, "timestamp": obj.get("timestamp"), "uuid": obj.get("uuid")}
    if images:
        msg["images"] = images
    return msg


def _parse_single_jsonl_entry(line: str) -> dict | list | None:
    """Parse a single JSONL line into message dict(s). Returns None if not a message."""
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None

    msg_type = obj.get("type")

    if msg_type == "user":
        content = obj.get("message", {}).get("content")
        if isinstance(content, str):
            if _is_hidden_claude_user_entry(obj, content):
                return None
            return {
                "role": "user",
                "content": content,
                "timestamp": obj.get("timestamp"),
                "uuid": obj.get("uuid"),
            }
        elif isinstance(content, list):
            results = []
            for item in content:
                if item.get("type") == "tool_result":
                    raw = item.get("content", "")
                    images = []
                    text_parts = []
                    if isinstance(raw, list):
                        for block in raw:
                            if block.get("type") == "image":
                                src = block.get("source", {})
                                if src.get("type") == "base64" and src.get("data"):
                                    mt = src.get("media_type", "image/png")
                                    images.append(f"data:{mt};base64,{src['data']}")
                            elif block.get("type") == "text":
                                text_parts.append(block.get("text", ""))
                            else:
                                text_parts.append(str(block)[:5000])
                        display = "\n".join(text_parts) if text_parts else ""
                    else:
                        display = str(raw)[:50000]
                    result = {
                        "role": "tool_result",
                        "content": display,
                        "toolUseId": item.get("tool_use_id"),
                        "timestamp": obj.get("timestamp"),
                    }
                    if images:
                        result["images"] = images
                    results.append(result)
            if not results:
                return _user_blocks_message(obj, content)
            return results

    elif msg_type == "assistant":
        content = obj.get("message", {}).get("content")
        if isinstance(content, list):
            parts = []
            for item in content:
                item_type = item.get("type")
                if item_type == "text":
                    parts.append({"type": "text", "text": item.get("text", "")})
                elif item_type == "thinking":
                    text = item.get("thinking", "")
                    parts.append({
                        "type": "thinking",
                        "text": text[:5000] + ("..." if len(text) > 5000 else ""),
                    })
                elif item_type == "tool_use":
                    input_data = item.get("input", {})
                    name = item.get("name", "unknown")
                    input_summary = json.dumps(input_data, ensure_ascii=False)
                    if len(input_summary) > 2000:
                        input_summary = input_summary[:2000] + "..."
                    part = {
                        "type": "tool_use",
                        "name": name,
                        "id": item.get("id"),
                        "inputSummary": input_summary,
                    }
                    if name == "AskUserQuestion" and isinstance(input_data.get("questions"), list):
                        part["askQuestions"] = input_data["questions"]
                    parts.append(part)
            if parts:
                return {
                    "role": "assistant",
                    "parts": parts,
                    "timestamp": obj.get("timestamp"),
                    "uuid": obj.get("uuid"),
                    "model": obj.get("message", {}).get("model"),
                }

    return None


def _safe_jsonl_path(session_id: str, cwd: str) -> str | None:
    """Build JSONL path and verify it stays within a known PROJECTS_DIR."""
    slug = cwd_to_slug(cwd)
    for pdir in ALL_PROJECTS_DIRS:
        path = os.path.join(pdir, slug, f"{session_id}.jsonl")
        resolved = os.path.realpath(path)
        if resolved.startswith(os.path.realpath(pdir) + os.sep):
            if os.path.exists(path):
                return path
    # Fallback: return primary path even if file doesn't exist yet
    path = os.path.join(PROJECTS_DIR, cwd_to_slug(cwd), f"{session_id}.jsonl")
    resolved = os.path.realpath(path)
    if not resolved.startswith(os.path.realpath(PROJECTS_DIR) + os.sep):
        return None
    return path


def get_jsonl_path(session_id: str, cwd: str) -> str | None:
    """Get JSONL file path for a session."""
    path = _safe_jsonl_path(session_id, cwd)
    if not path:
        return None
    return path if os.path.exists(path) else None


def parse_jsonl_line(line: str) -> dict | None:
    """Parse a single JSONL line into a display message. Returns None if not displayable."""
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None

    msg_type = obj.get("type")

    if msg_type == "user":
        content = obj.get("message", {}).get("content")
        if isinstance(content, str):
            if _is_hidden_claude_user_entry(obj, content):
                return None
            return {
                "role": "user",
                "content": content,
                "timestamp": obj.get("timestamp"),
                "uuid": obj.get("uuid"),
            }
        elif isinstance(content, list):
            results = []
            for item in content:
                if item.get("type") == "tool_result":
                    raw = item.get("content", "")
                    images = []
                    text_parts = []
                    if isinstance(raw, list):
                        for block in raw:
                            if block.get("type") == "image":
                                src = block.get("source", {})
                                if src.get("type") == "base64" and src.get("data"):
                                    mt = src.get("media_type", "image/png")
                                    images.append(f"data:{mt};base64,{src['data']}")
                            elif block.get("type") == "text":
                                text_parts.append(block.get("text", ""))
                            else:
                                text_parts.append(str(block)[:5000])
                        display = "\n".join(text_parts) if text_parts else ""
                    else:
                        display = str(raw)[:50000]
                    result = {
                        "role": "tool_result",
                        "content": display,
                        "toolUseId": item.get("tool_use_id"),
                        "timestamp": obj.get("timestamp"),
                    }
                    if images:
                        result["images"] = images
                    results.append(result)
            if not results:
                return _user_blocks_message(obj, content)
            return results

    elif msg_type == "assistant":
        content = obj.get("message", {}).get("content")
        if isinstance(content, list):
            parts = []
            for item in content:
                item_type = item.get("type")
                if item_type == "text":
                    parts.append({"type": "text", "text": item.get("text", "")})
                elif item_type == "thinking":
                    text = item.get("thinking", "")
                    parts.append({
                        "type": "thinking",
                        "text": text[:5000] + ("..." if len(text) > 5000 else ""),
                    })
                elif item_type == "tool_use":
                    input_data = item.get("input", {})
                    name = item.get("name", "unknown")
                    input_summary = json.dumps(input_data, ensure_ascii=False)
                    if len(input_summary) > 2000:
                        input_summary = input_summary[:2000] + "..."
                    part = {
                        "type": "tool_use",
                        "name": name,
                        "id": item.get("id"),
                        "inputSummary": input_summary,
                    }
                    if name == "AskUserQuestion" and isinstance(input_data.get("questions"), list):
                        part["askQuestions"] = input_data["questions"]
                    parts.append(part)
            if parts:
                return {
                    "role": "assistant",
                    "parts": parts,
                    "timestamp": obj.get("timestamp"),
                    "uuid": obj.get("uuid"),
                    "model": obj.get("message", {}).get("model"),
                }

    return None


def rewind_session(session_id: str, cwd: str, target_uuid: str, mode: str) -> dict:
    """Rewind or fork a session to a specific message UUID.

    mode="rewind": truncate JSONL in place (backup to .bak).
    mode="fork": create new session with truncated history.
    """
    if not _validate_session_id(session_id):
        return {"success": False, "error": "Invalid session ID"}
    if not _SESSION_ID_RE.match(target_uuid):
        return {"success": False, "error": "Invalid target UUID"}

    jsonl_path = _safe_jsonl_path(session_id, cwd)
    if not jsonl_path or not os.path.exists(jsonl_path):
        return {"success": False, "error": "Session history file not found"}

    # Read all lines, find the target
    try:
        with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError as e:
        return {"success": False, "error": f"Cannot read history: {e}"}

    target_line_idx = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if obj.get("uuid") == target_uuid:
            target_line_idx = i
            break

    if target_line_idx is None:
        return {"success": False, "error": "Target message UUID not found in history"}

    truncated_lines = lines[:target_line_idx + 1]

    if mode == "rewind":
        # Backup original
        bak_path = jsonl_path + ".bak"
        try:
            shutil.copy2(jsonl_path, bak_path)
        except OSError:
            pass

        # Write truncated content
        try:
            with open(jsonl_path, "w", encoding="utf-8") as f:
                f.writelines(truncated_lines)
        except OSError as e:
            return {"success": False, "error": f"Failed to write truncated file: {e}"}

        return {"success": True, "linesKept": len(truncated_lines), "backup": bak_path}

    elif mode == "fork":
        new_session_id = str(uuid_mod.uuid4())
        # Write to same directory as original
        parent_dir = os.path.dirname(jsonl_path)
        new_jsonl_path = os.path.join(parent_dir, f"{new_session_id}.jsonl")

        # Replace sessionId in the content
        new_lines = []
        for line in truncated_lines:
            new_lines.append(line.replace(session_id, new_session_id))

        try:
            with open(new_jsonl_path, "w", encoding="utf-8") as f:
                f.writelines(new_lines)
        except OSError as e:
            return {"success": False, "error": f"Failed to create fork: {e}"}

        # Create session metadata so it appears in discover_sessions
        meta = {
            "sessionId": new_session_id,
            "cwd": cwd,
            "pid": 0,
            "startedAt": time.time(),
            "kind": "interactive",
            "forkedFrom": session_id,
        }
        meta_path = os.path.join(SESSIONS_DIR, f"{new_session_id}.json")
        try:
            os.makedirs(SESSIONS_DIR, exist_ok=True)
            with open(meta_path, "w") as f:
                json.dump(meta, f)
        except OSError:
            pass

        return {
            "success": True,
            "newSessionId": new_session_id,
            "linesKept": len(new_lines),
        }

    return {"success": False, "error": "Invalid mode"}


def search_history(query: str, session_id: str | None = None,
                   cwd: str | None = None, limit: int = 50) -> list[dict]:
    """Search conversation history across sessions. Returns matching messages."""
    query_lower = query.lower()
    results = []

    if session_id and cwd:
        # Search single session
        jsonl_path = _safe_jsonl_path(session_id, cwd)
        if jsonl_path and os.path.exists(jsonl_path):
            _search_single_file(jsonl_path, session_id, cwd, query_lower, results, limit)
    else:
        # Search all sessions
        for pdir in get_projects_dirs():
            if not os.path.isdir(pdir):
                continue
            for slug_dir in os.listdir(pdir):
                slug_path = os.path.join(pdir, slug_dir)
                if not os.path.isdir(slug_path):
                    continue
                for fname in os.listdir(slug_path):
                    if not fname.endswith(".jsonl"):
                        continue
                    sid = fname[:-6]  # strip .jsonl
                    if not _SESSION_ID_RE.match(sid):
                        continue
                    fpath = os.path.join(slug_path, fname)
                    # Derive cwd from slug (reverse of cwd_to_slug, approximate)
                    file_cwd = "/" + slug_dir.replace("-", "/")
                    _search_single_file(fpath, sid, file_cwd, query_lower, results, limit)
                    if len(results) >= limit:
                        break
                if len(results) >= limit:
                    break
            if len(results) >= limit:
                break

    return results[:limit]


def _search_single_file(jsonl_path: str, session_id: str, cwd: str,
                         query_lower: str, results: list, limit: int):
    """Search a single JSONL file for matching messages."""
    cwd_parts = [p for p in cwd.split("/") if p]
    cwd_short = cwd_parts[-1] if cwd_parts else cwd

    try:
        with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if len(results) >= limit:
                    return
                stripped = line.strip()
                if not stripped:
                    continue
                # Quick pre-filter: skip lines that can't possibly match
                if query_lower not in stripped.lower():
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue

                msg_type = obj.get("type")
                msg_uuid = obj.get("uuid")
                if not msg_uuid or msg_type not in ("user", "assistant"):
                    continue

                # Extract searchable text
                text = _extract_search_text(obj)
                if not text:
                    continue

                idx = text.lower().find(query_lower)
                if idx < 0:
                    continue

                # Build snippet (80 chars around match)
                start = max(0, idx - 40)
                end = min(len(text), idx + len(query_lower) + 40)
                snippet = text[start:end]
                if start > 0:
                    snippet = "..." + snippet
                if end < len(text):
                    snippet = snippet + "..."

                results.append({
                    "sessionId": session_id,
                    "uuid": msg_uuid,
                    "role": msg_type,
                    "snippet": snippet,
                    "timestamp": obj.get("timestamp"),
                    "cwdShort": cwd_short,
                })
    except OSError:
        pass


def _extract_search_text(obj: dict) -> str:
    """Extract plain text content from a JSONL message object."""
    content = obj.get("message", {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(item.get("text", ""))
                elif item.get("type") == "tool_use":
                    parts.append(item.get("name", ""))
                    inp = item.get("input", {})
                    if isinstance(inp, dict):
                        for v in inp.values():
                            if isinstance(v, str):
                                parts.append(v[:500])
        return " ".join(parts)
    return ""
