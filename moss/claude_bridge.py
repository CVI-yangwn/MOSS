"""Claude CLI bridge - spawn subprocess, parse NDJSON stream."""

import asyncio
import json
import os
from typing import AsyncGenerator

try:
    from .paths import CLAUDE_BIN as _DISCOVERED_BIN
except ImportError:
    from paths import CLAUDE_BIN as _DISCOVERED_BIN

if not _DISCOVERED_BIN:
    raise RuntimeError(
        "Claude CLI not found. Install with: npm install -g @anthropic-ai/claude-code "
        "or set the CLAUDE_BIN environment variable."
    )

CLAUDE_BIN = _DISCOVERED_BIN

# Per-session locks to prevent concurrent messages
_session_locks: dict[str, asyncio.Lock] = {}


def get_session_lock(session_id: str) -> asyncio.Lock:
    if session_id not in _session_locks:
        _session_locks[session_id] = asyncio.Lock()
    return _session_locks[session_id]


async def stream_claude_response(
    message: str,
    session_id: str | None = None,
    cwd: str | None = None,
    cancel_event: asyncio.Event | None = None,
) -> AsyncGenerator[dict, None]:
    """
    Spawn claude CLI and yield parsed NDJSON events.

    If session_id provided, resumes that session with -r.
    CWD sets the working directory for the subprocess.
    cancel_event: if set, terminate the subprocess early.
    """
    cmd = [
        CLAUDE_BIN,
        "-p", message,
        "--output-format", "stream-json",
        "--verbose",
    ]

    if session_id:
        cmd.extend(["-r", session_id])

    effective_cwd = cwd or os.path.expanduser("~")
    if not os.path.isdir(effective_cwd):
        yield {"type": "error", "message": f"CWD no longer exists: {effective_cwd}"}
        return

    env = os.environ.copy()
    # Ensure node is in PATH
    node_dir = os.path.dirname(CLAUDE_BIN)
    if node_dir not in env.get("PATH", ""):
        env["PATH"] = node_dir + ":" + env.get("PATH", "")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=effective_cwd,
        env=env,
    )

    try:
        async for raw_line in proc.stdout:
            # Check for cancellation
            if cancel_event and cancel_event.is_set():
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    proc.kill()
                yield {"type": "error", "message": "Cancelled by user"}
                return

            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
                yield event
            except json.JSONDecodeError:
                yield {"type": "raw", "text": line[:500]}

        # Check stderr for errors
        stderr_data = await proc.stderr.read()
        if stderr_data:
            stderr_text = stderr_data.decode("utf-8", errors="replace").strip()
            if stderr_text:
                yield {"type": "stderr", "text": stderr_text[:1000]}

        await proc.wait()

        if proc.returncode and proc.returncode != 0:
            yield {"type": "error", "message": f"Claude CLI exited with code {proc.returncode}"}

    except asyncio.CancelledError:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5.0)
        except asyncio.TimeoutError:
            proc.kill()
        raise
    except Exception as e:
        yield {"type": "error", "message": str(e)}
        if proc.returncode is None:
            proc.terminate()


def simplify_stream_event(event: dict) -> dict | None:
    """Convert raw Claude NDJSON event to simplified frontend event."""
    event_type = event.get("type")

    if event_type == "system" and event.get("subtype") == "init":
        return {
            "type": "init",
            "sessionId": event.get("session_id"),
            "model": event.get("model"),
        }

    if event_type == "stream_event":
        inner = event.get("event", {})
        inner_type = inner.get("type")

        if inner_type == "content_block_delta":
            delta = inner.get("delta", {})
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                return {"type": "text_delta", "text": delta.get("text", "")}
            if delta_type == "thinking_delta":
                return {"type": "thinking_delta", "text": delta.get("thinking", "")}
            if delta_type == "input_json_delta":
                return {
                    "type": "tool_input_delta",
                    "partialJson": delta.get("partial_json", ""),
                }

        if inner_type == "content_block_start":
            block = inner.get("content_block", {})
            if block.get("type") == "tool_use":
                return {
                    "type": "tool_use_start",
                    "name": block.get("name", "unknown"),
                    "id": block.get("id"),
                }
            if block.get("type") == "thinking":
                return {"type": "thinking_start"}

        if inner_type == "content_block_stop":
            return {"type": "block_stop", "index": inner.get("index")}

        if inner_type == "message_stop":
            return {"type": "message_stop"}

        return None  # Skip other stream events

    if event_type == "assistant":
        content = event.get("message", {}).get("content", [])
        parts = []
        for item in content:
            item_type = item.get("type")
            if item_type == "text":
                parts.append({"type": "text", "text": item.get("text", "")})
            elif item_type == "tool_use":
                input_data = item.get("input", {})
                name = item.get("name", "unknown")
                input_str = json.dumps(input_data, ensure_ascii=False)
                if len(input_str) > 2000:
                    input_str = input_str[:2000] + "..."
                tool_part = {
                    "type": "tool_use",
                    "name": name,
                    "inputSummary": input_str,
                }
                if name == "AskUserQuestion" and isinstance(input_data.get("questions"), list):
                    tool_part["askQuestions"] = input_data["questions"]
                parts.append(tool_part)
        if parts:
            return {
                "type": "assistant_message",
                "parts": parts,
                "model": event.get("message", {}).get("model"),
            }

    if event_type == "result":
        return {
            "type": "result",
            "success": event.get("subtype") == "success",
            "text": event.get("result", ""),
            "cost": event.get("total_cost_usd"),
            "duration": event.get("duration_ms"),
            "sessionId": event.get("session_id"),
        }

    if event_type == "error":
        return event

    # Surface progress events (waiting_for_task, hook_progress, etc.)
    if event_type == "progress":
        data = event.get("data", {})
        dtype = data.get("type") if isinstance(data, dict) else None
        if dtype == "waiting_for_task":
            return {
                "type": "waiting_for_task",
                "taskDescription": data.get("taskDescription", ""),
                "taskType": data.get("taskType", ""),
            }
        if dtype == "hook_progress":
            return {
                "type": "hook_running",
                "hookEvent": data.get("hookEvent", ""),
                "hookName": data.get("hookName", ""),
            }
        return None

    # Surface API errors (rate limits, retries)
    if event_type == "system" and event.get("subtype") == "api_error":
        return {
            "type": "error",
            "message": f"API error: {event.get('error', 'unknown')}",
            "retryIn": event.get("retryIn"),
        }

    return None
