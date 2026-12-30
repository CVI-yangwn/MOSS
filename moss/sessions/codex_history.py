"""Codex rollout JSONL parsing."""

import hashlib
import json
import os
import re
import threading
from pathlib import Path

from .ids import _validate_session_id


CODEX_HISTORY_TAIL_MAX_BYTES = int(os.environ.get("MOSS_CODEX_HISTORY_TAIL_MAX_BYTES", str(6 * 1024 * 1024)))


_CODEX_MESSAGE_OFFSETS_CACHE: dict[str, tuple[tuple[int, int], list[int]]] = {}
_CODEX_MESSAGE_OFFSETS_CACHE_LOCK = threading.Lock()


_JS_STRING = r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)"""
_JS_CMD_RE = re.compile(r"\bcmd\s*:\s*" + _JS_STRING)
_JS_CMD_LIST_RE = re.compile(r"\b(?:cmds?|commands?)\s*=\s*\[(.*?)\]", re.S)
_JS_STRING_RE = re.compile(_JS_STRING)
_JS_CMD_VAR_RE = re.compile(r"\b(?:const|let|var)\s+cmd\s*=\s*" + _JS_STRING)
_PATCH_FILE_RE = re.compile(r"\*\*\* (Add|Update|Delete) File: ([^\\\"\n`]+)")
_JS_WORKDIR_RE = re.compile(r"\bworkdir\s*:\s*" + _JS_STRING)


def _js_string_value(literal: str) -> str:
    quote, body = literal[0], literal[1:-1]
    if quote == "`":
        return body
    if quote == "'":
        body = body.replace('\\\'', "'").replace('"', '\\"')
    else:
        body = body.replace("\\'", "'")
    try:
        return json.loads('"' + body + '"')
    except ValueError:
        return body


def _codex_tool_view(name: str, args: str) -> tuple[str, str]:
    """Show a Codex tool call the way a Claude one reads: ``Bash`` plus the command.

    Codex's ``exec`` tool takes JavaScript that calls ``tools.exec_command({cmd})``
    (often several at once), so the raw input is code, not something a row can
    summarise. Pull the commands out; anything unrecognised keeps its original form.
    """
    if name == "exec_command":
        try:
            data = json.loads(args)
        except ValueError:
            return "Bash", json.dumps({"command": args[:2000]}, ensure_ascii=False)
        cmd = str(data.get("cmd") or "")
        out = {"command": cmd}
        if data.get("workdir"):
            out["workdir"] = data["workdir"]
        return "Bash", json.dumps(out, ensure_ascii=False)
    if name == "exec" and "exec_command" in args:
        cmds = [_js_string_value(m.group(1)) for m in _JS_CMD_RE.finditer(args)]
        if not cmds:
            cmds = [_js_string_value(m.group(1)) for m in _JS_CMD_VAR_RE.finditer(args)]
        if not cmds:
            listed = _JS_CMD_LIST_RE.search(args)
            if listed:
                cmds = [_js_string_value(m.group(1)) for m in _JS_STRING_RE.finditer(listed.group(1))]
        cmds = [c for c in cmds if c.strip()]
        if cmds:
            out = {"command": "\n".join(cmds)}
            workdir = _JS_WORKDIR_RE.search(args)
            if workdir:
                out["workdir"] = _js_string_value(workdir.group(1))
            return "Bash", json.dumps(out, ensure_ascii=False)
    if name == "exec" and "tools.write_stdin" in args and "exec_command" not in args:
        return "Sleep", json.dumps({"description": "读取后台命令的输出"}, ensure_ascii=False)
    if name == "exec" and "apply_patch" in args:
        files = [(verb, path.strip()) for verb, path in _PATCH_FILE_RE.findall(args)]
        if files:
            verbs = {"Add": "新增", "Update": "修改", "Delete": "删除"}
            return "Edit", json.dumps({
                "file_path": files[0][1],
                "description": "；".join(f"{verbs[v]} {pth.rsplit('/', 1)[-1]}" for v, pth in files[:6]),
            }, ensure_ascii=False)
    if name == "sleep":
        try:
            ms = int(json.loads(args).get("duration_ms") or 0)
        except (ValueError, AttributeError, TypeError):
            return name, args
        return "Sleep", json.dumps({"description": f"等待 {ms / 1000:g} 秒"}, ensure_ascii=False)
    return name, args


def _parse_codex_jsonl_entry(obj: dict) -> dict | None:
    """Parse a Codex JSONL object into a display message."""
    obj_type = obj.get("type")
    timestamp = obj.get("timestamp")

    if obj_type == "event_msg":
        payload = obj.get("payload", {})
        pt = payload.get("type")
        if pt == "user_message":
            msg = payload.get("message", "")
            return {
                "role": "user",
                "content": msg,
                "timestamp": timestamp,
                "uuid": _codex_text_uuid("user", timestamp, msg),
            }
        elif pt == "agent_message":
            msg = payload.get("message", "")
            return {
                "role": "assistant",
                "parts": [{"type": "text", "text": msg}],
                "timestamp": timestamp,
                "uuid": _codex_text_uuid("assistant", timestamp, msg),
            }
        elif pt == "task_complete" and payload.get("error"):
            error = payload.get("error")
            msg = error.get("message", "") if isinstance(error, dict) else str(error)
            msg = re.sub(r"(?:sk|moss-mcp)-[A-Za-z0-9_-]+", "<redacted>", msg)
            return {
                "role": "assistant",
                "parts": [{"type": "text", "text": "[Codex error] " + (msg or "turn failed")}],
                "timestamp": timestamp,
                "uuid": _codex_text_uuid("assistant-error", timestamp, msg),
                "error": True,
            }
        return None

    if obj_type == "response_item":
        payload = obj.get("payload", {})
        pt = payload.get("type")

        # Tool call (codex "working" steps: shell commands etc.) — surface as a
        # collapsible tool_use part so the UI renders it folded by default.
        if pt in ("function_call", "custom_tool_call"):
            name = payload.get("name", "tool")
            args = payload.get("arguments") or payload.get("input") or ""
            name, summary = _codex_tool_view(name, args if isinstance(args, str) else json.dumps(args, ensure_ascii=False))
            return {
                "role": "assistant",
                "parts": [{
                    "type": "tool_use",
                    "name": name,
                    "inputSummary": summary,
                    "id": payload.get("call_id", ""),
                    "_expanded": False,
                }],
                "timestamp": timestamp,
                "uuid": hashlib.md5(f"{timestamp}:toolcall:{payload.get('call_id','')}".encode()).hexdigest(),
            }
        # Tool output — surface as a collapsible tool_result message.
        # custom_tool_call_output may contain images (input_image items).
        if pt in ("function_call_output", "custom_tool_call_output"):
            out = payload.get("output", "")
            images = []
            if isinstance(out, list):
                text_parts = []
                for item in out:
                    if not isinstance(item, dict):
                        continue
                    it = item.get("type", "")
                    if it in ("input_text", "text"):
                        text_parts.append(item.get("text", ""))
                    elif it == "input_image":
                        img_url = item.get("image_url", "")
                        if img_url:
                            images.append(img_url)
                out_str = "\n".join(text_parts) if text_parts else ""
            elif isinstance(out, dict):
                out_str = out.get("content", "") or json.dumps(out, ensure_ascii=False)
            else:
                out_str = str(out)
            result_msg = {
                "role": "tool_result",
                "content": out_str,
                "timestamp": timestamp,
                "uuid": hashlib.md5(f"{timestamp}:tooloutput:{payload.get('call_id','')}".encode()).hexdigest(),
                "_expanded": False,
            }
            if images:
                result_msg["images"] = images
                result_msg["_expanded"] = True
            return result_msg
        # Reasoning: codex stores it encrypted (summary[] is empty), so there's
        # nothing human-readable to show — skip. If a plaintext summary ever
        # appears, surface it as a collapsible thinking part.
        if pt == "reasoning":
            summary = payload.get("summary", []) or []
            texts = [s.get("text", "") for s in summary if isinstance(s, dict) and s.get("text")]
            if not texts:
                return None
            return {
                "role": "assistant",
                "parts": [{"type": "thinking", "text": "\n".join(texts), "_expanded": False}],
                "timestamp": timestamp,
                "uuid": hashlib.md5(f"{timestamp}:reasoning:{texts[0][:80]}".encode()).hexdigest(),
            }

        role = payload.get("role")
        content = payload.get("content", "")
        if role in ("developer", None) or not content:
            return None
        # Extract text from content (can be string or list of content parts)
        text = ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts = []
            for c in content:
                if isinstance(c, dict):
                    if c.get("type") == "input_text":
                        parts.append(c.get("text", ""))
                    elif c.get("type") == "output_text":
                        parts.append(c.get("text", ""))
                    elif c.get("type") == "tool_use":
                        parts.append(f"[tool: {c.get('name', '?')}]")
            text = "\n".join(parts)
        if not text.strip():
            return None
        if role == "user":
            return {
                "role": "user",
                "content": text,
                "timestamp": timestamp,
                "uuid": _codex_text_uuid("user", timestamp, text),
            }
        elif role == "assistant":
            return {
                "role": "assistant",
                "parts": [{"type": "text", "text": text}],
                "timestamp": timestamp,
                "uuid": _codex_text_uuid("assistant", timestamp, text),
            }
        return None

    return None


def _codex_text_uuid(role: str, timestamp: str | None, text: str) -> str:
    # Codex writes the same text as both event_msg and response_item, usually
    # milliseconds apart. Collapse those twin records without merging later
    # repeated messages that happen to have identical text.
    ts = str(timestamp or "")
    second = ts.split(".")[0] if "." in ts else ts[:19]
    return hashlib.md5(f"{second}:{role}:{text[:500]}".encode()).hexdigest()


def parse_codex_jsonl_line(line: str) -> dict | None:
    """Parse a single Codex JSONL line for WebSocket streaming."""
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    return _parse_codex_jsonl_entry(obj)


def _codex_private_fork_snapshot(jsonl_path: str, parent_id: str) -> Path | None:
    path = Path(jsonl_path).resolve()
    sessions = next((ancestor for ancestor in path.parents if ancestor.name == "sessions"), None)
    if sessions is None:
        return None
    snapshot_dir = sessions / "moss-fork-sources" / parent_id
    candidates = list(snapshot_dir.glob(f"rollout-*-{parent_id}.jsonl"))
    return candidates[0] if len(candidates) == 1 and candidates[0].is_file() and not candidates[0].is_symlink() else None


def parse_codex_history(jsonl_path: str, limit: int = 200, offset: int = 0) -> list[dict]:
    """Parse a newest-first page window while returning messages chronologically."""
    offset = max(0, int(offset or 0))
    # Native Codex forks can store inherited turns in a private parent rollout.
    # Follow only MOSS's immutable, same-home snapshots, never the live source.
    try:
        with open(jsonl_path, encoding="utf-8") as stream:
            first = json.loads(stream.readline())
        parent_id = first.get("payload", {}).get("forked_from_id") if first.get("type") == "session_meta" else None
        if _validate_session_id(parent_id):
            snapshot = _codex_private_fork_snapshot(jsonl_path, parent_id)
            if snapshot:
                inherited = _parse_codex_history_full(str(snapshot), 0)
                child = _parse_codex_history_full(jsonl_path, 0)
                return _slice_codex_history_window(inherited + child, limit, offset)
    except (OSError, ValueError, StopIteration):
        pass
    if limit > 0:
        messages = _parse_codex_history_tail(jsonl_path, limit + offset)
        if messages is not None:
            return _slice_codex_history_window(messages, limit, offset)
        return _parse_codex_history_offset_page(jsonl_path, limit, offset)
    messages = _parse_codex_history_full(jsonl_path, 0)
    return _slice_codex_history_window(messages, limit, offset)


def _slice_codex_history_window(messages: list[dict], limit: int, offset: int) -> list[dict]:
    if limit <= 0:
        return messages
    end = max(0, len(messages) - offset)
    start = max(0, end - limit)
    return messages[start:end]


def _codex_message_dedup_key(msg: dict) -> str:
    part0 = (msg.get("parts") or [{}])[0]
    if msg["role"] == "tool_result" or part0.get("type") == "tool_use":
        return f"{msg['role']}:{msg.get('uuid', '')}"
    text = msg.get("content", "") or ""
    if not text and msg.get("parts"):
        text = part0.get("text", "")
    return f"{msg['role']}:{text[:200]}"


def _codex_history_message_offsets(jsonl_path: str) -> list[int]:
    try:
        stat = os.stat(jsonl_path)
        signature = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return []
    with _CODEX_MESSAGE_OFFSETS_CACHE_LOCK:
        cached = _CODEX_MESSAGE_OFFSETS_CACHE.get(jsonl_path)
        if cached and cached[0] == signature:
            return cached[1]

    offsets: list[int] = []
    seen_content: set[str] = set()
    try:
        with open(jsonl_path, "rb") as source:
            while True:
                line_offset = source.tell()
                raw_line = source.readline()
                if not raw_line:
                    break
                msg = parse_codex_jsonl_line(raw_line.decode("utf-8", errors="replace"))
                if not msg:
                    continue
                dedup_key = _codex_message_dedup_key(msg)
                if dedup_key in seen_content:
                    continue
                seen_content.add(dedup_key)
                offsets.append(line_offset)
    except OSError:
        return []
    with _CODEX_MESSAGE_OFFSETS_CACHE_LOCK:
        if len(_CODEX_MESSAGE_OFFSETS_CACHE) >= 256:
            _CODEX_MESSAGE_OFFSETS_CACHE.clear()
        _CODEX_MESSAGE_OFFSETS_CACHE[jsonl_path] = (signature, offsets)
    return offsets


def _parse_codex_history_offset_page(jsonl_path: str, limit: int, offset: int) -> list[dict]:
    offsets = _codex_history_message_offsets(jsonl_path)
    end = max(0, len(offsets) - offset)
    start = max(0, end - limit)
    messages: list[dict] = []
    try:
        with open(jsonl_path, "rb") as source:
            for line_offset in offsets[start:end]:
                source.seek(line_offset)
                msg = parse_codex_jsonl_line(source.readline().decode("utf-8", errors="replace"))
                if msg:
                    messages.append(msg)
    except OSError:
        return []
    return messages


def _parse_codex_history_tail(jsonl_path: str, limit: int) -> list[dict] | None:
    try:
        file_size = os.path.getsize(jsonl_path)
    except OSError:
        return []
    if file_size <= 200_000:
        return None

    tail_bytes = min(file_size, max(1_000_000, min(CODEX_HISTORY_TAIL_MAX_BYTES, limit * 30_000)))
    start_pos = max(0, file_size - tail_bytes)
    try:
        with open(jsonl_path, "rb") as f:
            f.seek(start_pos)
            if start_pos > 0:
                f.readline()
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []

    messages = _parse_codex_history_lines(lines)
    if start_pos > 0 and len(messages) < limit:
        return None
    return messages


def _parse_codex_history_full(jsonl_path: str, limit: int = 200) -> list[dict]:
    try:
        with open(jsonl_path) as f:
            messages = _parse_codex_history_lines(f)
    except OSError:
        messages = []
    return messages[-limit:] if limit else messages


def _parse_codex_history_lines(lines) -> list[dict]:
    messages = []
    seen_content = set()
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = _parse_codex_jsonl_entry(obj)
        if msg:
            dedup_key = _codex_message_dedup_key(msg)
            if dedup_key in seen_content:
                continue
            seen_content.add(dedup_key)
            messages.append(msg)
    return messages
