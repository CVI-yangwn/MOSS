# Codex CLI Session Integration into MOSS

## Overview
This document outlines the key technical findings needed to integrate Codex CLI session history into MOSS, which currently manages Claude Code sessions. Both agents store session history in JSONL format but with fundamentally different structures.

---

## 1. CODEX SESSION JSONL FORMAT

### File Location
```
~/.codex/sessions/YYYY/MM/DD/rollout-<timestamp>-<session-id>.jsonl
```

### Top-Level Event Structure
Each line is a JSON object with this shape:

```python
{
    "timestamp": "2026-05-25T12:39:01.298Z",  # ISO-8601
    "type": "event_type",                      # see below
    "payload": { ... }                         # varies by type
}
```

### Event Types Distribution
In a typical Codex session:
- `session_meta` (1): Contains session initialization, CWD, CLI version, base instructions
- `turn_context` (N): Defines each turn's context (CWD, date, permissions, model, mode)
- `response_item` (N): Structured message content (user/assistant with typed content blocks)
- `event_msg` (N): Wrapper for various event payloads

### 1.1 session_meta Event (Initial Metadata)
**Type:** `session_meta` (appears once at session start)

```json
{
  "timestamp": "2026-05-25T12:39:01.298Z",
  "type": "session_meta",
  "payload": {
    "id": "019e5f25-3953-7982-939e-97f8fd33c371",      // session UUID
    "timestamp": "2026-05-25T12:38:55.571Z",           // session creation time
    "cwd": "/workspace/project",                // working directory
    "originator": "codex-tui",                         // always "codex-tui"
    "cli_version": "0.133.0",                          // Codex CLI version
    "source": "cli",
    "thread_source": "user",
    "model_provider": "ebill",
    "base_instructions": {
      "text": "You are Codex, a coding agent based on GPT-5..."  // system prompt
    }
  }
}
```

**Key extraction points:**
- `payload.id` → sessionId (maps to Claude's sessionId)
- `payload.cwd` → working directory
- `payload.timestamp` → startedAt
- `payload.cli_version` → agent version

---

### 1.2 turn_context Event (Per-Turn Metadata)
**Type:** `turn_context` (one per turn/task)

```json
{
  "timestamp": "2026-05-25T12:56:28.761Z",
  "type": "turn_context",
  "payload": {
    "turn_id": "019e5f35-4b4d-7bb1-9c62-6fef8b80afcd",
    "cwd": "/workspace/project",
    "current_date": "2026-05-25",
    "timezone": "Etc/UTC",
    "approval_policy": "on-request",
    "sandbox_policy": {
      "type": "workspace-write",
      "writable_roots": ["/root/.codex/memories"],
      "network_access": false
    },
    "permission_profile": {
      "type": "managed",
      "file_system": { ... },
      "network": "restricted"
    },
    "model": "gpt-5.5",
    "personality": "pragmatic",
    "collaboration_mode": {
      "mode": "default",
      "settings": { ... }
    },
    "realtime_active": false,
    "summary": "auto"
  }
}
```

**Key extraction points:**
- Defines context for subsequent messages in this turn
- `payload.turn_id` → identifies the turn/task
- Contains full permission/sandbox state

---

### 1.3 event_msg Event (Polymorphic Container)
**Type:** `event_msg` with nested `payload.type`

Various sub-types:

#### 1.3.1 user_message
```json
{
  "timestamp": "2026-05-25T12:39:01.312Z",
  "type": "event_msg",
  "payload": {
    "type": "user_message",
    "message": "hello, who are you?",
    "images": [],
    "local_images": [],
    "text_elements": []
  }
}
```

#### 1.3.2 agent_message
```json
{
  "timestamp": "2026-05-25T12:39:04.916Z",
  "type": "event_msg",
  "payload": {
    "type": "agent_message",
    "message": "Hello. I'm Codex...",
    "phase": "final_answer",
    "memory_citation": null
  }
}
```

#### 1.3.3 task_started / task_complete
```json
{
  "timestamp": "2026-05-25T12:39:01.301Z",
  "type": "event_msg",
  "payload": {
    "type": "task_started",
    "turn_id": "019e5f25-4faf-7202-9665-69ed80db5589",
    "started_at": 1779712741,
    "model_context_window": 258400,
    "collaboration_mode_kind": "default"
  }
}
```

```json
{
  "timestamp": "2026-05-25T12:39:04.927Z",
  "type": "event_msg",
  "payload": {
    "type": "task_complete",
    "turn_id": "019e5f25-4faf-7202-9665-69ed80db5589",
    "last_agent_message": "...",
    "completed_at": 1779712744,
    "duration_ms": 3628,
    "time_to_first_token_ms": 2767
  }
}
```

#### 1.3.4 token_count
```json
{
  "timestamp": "2026-05-25T12:39:04.919Z",
  "type": "event_msg",
  "payload": {
    "type": "token_count",
    "info": {
      "total_token_usage": {
        "input_tokens": 11557,
        "cached_input_tokens": 9088,
        "output_tokens": 45,
        "reasoning_output_tokens": 0,
        "total_tokens": 11602
      },
      "last_token_usage": { ... },
      "model_context_window": 258400
    },
    "rate_limits": { ... }
  }
}
```

---

### 1.4 response_item Event (Structured Content)
**Type:** `response_item` (Claude's main message format)

```json
{
  "timestamp": "2026-05-25T12:39:01.307Z",
  "type": "response_item",
  "payload": {
    "type": "message",
    "role": "user" | "assistant" | "developer",
    "content": [
      {
        "type": "input_text",
        "text": "..."
      }
    ],
    "phase": "final_answer"  // optional
  }
}
```

**Content block types:**
- `input_text`: Plain text content
- `output_text`: Rendered text output
- (likely: `tool_use`, `tool_result`, `thinking` like Claude Code)

---

## 2. CLAUDE CODE JSONL FORMAT (for comparison)

### File Location
```
~/.claude/projects/<cwd-slug>/<session-id>.jsonl
```

### Message Structure
```json
{
  "type": "user" | "assistant" | "system",
  "message": {
    "role": "user",
    "content": "text string" | [ {...} ]
  },
  "uuid": "uuid string",
  "timestamp": "2026-05-24T16:18:51.651Z",
  "sessionId": "53eab35a-094b-4df2-b38e-6936a3b1e5ac",
  "cwd": "/workspace/project/...",
  "version": "2.1.141",
  "gitBranch": "master"
}
```

### Key Differences from Codex
- **Flat structure**: No nested `payload` wrapper
- **Direct typing**: `type` field directly indicates "user"/"assistant"
- **One message per line**: Each user+assistant exchange is separate
- **UUID per message**: Each message has its own UUID
- **Inline metadata**: CWD, sessionId, version in every line
- **No turn_context**: Context is re-stated in every message line

---

## 3. MOSS SESSION DISCOVERY

### 3.1 discover_sessions() Function
**Location:** `moss/session_manager.py:158`

```python
def discover_sessions() -> list[dict]:
    """Discover all Claude Code sessions, deduplicated by sessionId.
    
    Uses smart scoring to prefer alive+tmux PIDs when multiple entries exist
    for the same sessionId. Results cached for 2 seconds.
    """
```

**Key logic:**
1. Scans `~/.claude/sessions/*.json` for session metadata files
2. Deduplicates by `sessionId`
3. Scores candidates: alive+tmux > alive+tty > alive > dead
4. For each session, builds:
   ```python
   {
       "sessionId": sid,
       "pid": data["pid"],
       "cwd": cwd,
       "cwdShort": cwd_short,
       "startedAt": data.get("startedAt"),
       "alive": alive,
       "kind": data.get("kind", "unknown"),
       "messageCount": msg_count,
       "lastActivity": last_timestamp,
       "lastUserMessage": last_user_msg,
       "hasHistory": os.path.exists(jsonl_path),
       "inTmux": tmux_pane,
   }
   ```

5. Finds JSONL history:
   ```python
   for pdir in get_projects_dirs():
       candidate = os.path.join(pdir, slug, f"{sid}.jsonl")
       if os.path.exists(candidate):
           jsonl_path = candidate
           break
   ```

### 3.2 Session Metadata Files
**Location:** `~/.claude/sessions/<session-id>.json`

Example:
```json
{
  "sessionId": "53eab35a-094b-4df2-b38e-6936a3b1e5ac",
  "pid": 1234,
  "cwd": "/workspace/project",
  "startedAt": 1716558731651,
  "kind": "interactive"
}
```

---

## 4. MOSS MESSAGE PARSING

### 4.1 _parse_single_jsonl_entry() Function
**Location:** `moss/session_manager.py:1214`

```python
def _parse_single_jsonl_entry(line: str) -> dict | list | None:
    """Parse a single JSONL line into message dict(s). Returns None if not displayable."""
```

**Current logic (Claude Code only):**
- Extracts `obj.get("type")` → "user" or "assistant"
- For user messages: extracts `message.content` (string or list)
  - Handles `tool_result` blocks with optional base64 images
- For assistant messages: extracts content array with:
  - `text` blocks → `{"type": "text", "text": "..."}`
  - `thinking` blocks → `{"type": "thinking", "text": "..."}`
  - `tool_use` blocks → `{"type": "tool_use", "name": ..., "id": ..., "inputSummary": ...}`

**Output format (normalized):**
```python
{
    "role": "user" | "assistant",
    "content": "text or summary",
    "timestamp": "ISO timestamp",
    "uuid": "message UUID",
}
```

### 4.2 parse_history() Function
**Location:** `moss/session_manager.py:1132`

```python
def parse_history(session_id: str, cwd: str, limit: int = 200, offset: int = 0) -> list[dict]:
    """Parse conversation history from JSONL file.
    
    Uses reverse reading when limit is small relative to file size,
    to avoid parsing the entire file for long sessions.
    """
```

**Performance optimization:**
- For large files with small limits: reads from end using tail
- Approximate msg_count from file size (avg ~2KB per message)
- Estimates: ~6KB per message when calculating needed bytes

---

## 5. WEBSOCKET STREAMING (ws.py)

### 5.1 websocket_chat Endpoint
**Location:** `moss/api/ws.py:36`

```python
@router.websocket("/ws/chat/{session_id}")
async def websocket_chat(websocket: WebSocket, session_id: str):
```

**Main coroutines:**
1. **producer()**: Receives user messages from WebSocket
   - Validates JSON
   - Queues on `queue.put_nowait(data["message"])`
   - Handles cancel/clear_queue commands

2. **consumer()**: Processes queued messages
   - For tmux sessions: adds to tmux queue, triggers tmux processor
   - For direct sessions: streams Claude response using `stream_claude_response()`
   - Sends `streaming_start`, streaming events, `streaming_end`

3. **file_watcher()**: Polls JSONL for new lines
   - Reads file incrementally via `_read_new_lines(path, pos)`
   - Parses new lines with `parse_jsonl_line(line)`
   - Skips messages already sent (deduped by UUID)
   - Sends `live_message` for external updates (e.g., tmux sessions)

4. **pane_watcher()**: For tmux sessions, polls pane state
   - `check_tmux_waiting()`: Detects user input prompts
   - `check_tmux_idle()`: Detects when idle
   - `check_pending_ask_question()`: Scans JSONL tail for unanswered AskUserQuestion

5. **heartbeat()**: Sends `ping` every 25s

### 5.2 File Watcher: _read_new_lines()
```python
def _read_new_lines(path: str, pos: int) -> tuple[list[str], int]:
    with open(path, "r") as f:
        f.seek(pos)
        lines = f.readlines()
    return lines, os.path.getsize(path)
```

**Key point:** Stateful reading via file position tracking

---

## 6. INTEGRATION REQUIREMENTS

### 6.1 Directory Structure
Need Codex equivalents of:
```
~/.claude/sessions/       ← Claude session metadata
~/.claude/projects/       ← Claude JSONL histories (by CWD slug)
```

**Codex currently has:**
```
~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl    ← Combined JSONL (no separate metadata)
~/.codex/memories/                              ← Persistent memory storage
```

### 6.2 Session Discovery
**Challenge:** Codex doesn't store separate metadata files
**Solution options:**
1. Parse `session_meta` event from each JSONL (always first line)
2. Create a metadata cache by scanning all Codex session files
3. Extract session metadata on first access

### 6.3 Message Parsing
**Challenge:** Completely different structures
**Solution:** 
1. Add codex-specific event type handling in `_parse_single_jsonl_entry()`
2. Map:
   - `event_msg.payload.type="user_message"` → user role
   - `event_msg.payload.type="agent_message"` → assistant role
   - `response_item.payload` with `role="user"|"assistant"` → typed content
3. Normalize both to common internal format

### 6.4 PID & Process Management
**Challenge:** Codex stores session ID as filename, not in metadata JSON
**Solution:**
1. No direct PID mapping available from Codex JSONL
2. Would need to match by CWD + name matching to find running Codex processes
3. Use process discovery via `ps` filtering for "codex" command

### 6.5 History File Location
**Claude Code pattern:**
```
~/.claude/projects/<cwd-slug>/<session-id>.jsonl
```

**Codex pattern:**
```
~/.codex/sessions/<YYYY>/<MM>/<DD>/<rollout-timestamp-session-id>.jsonl
```

**Challenge:** Need to normalize path scanning logic

---

## 7. KEY FUNCTION SIGNATURES

### MOSS Functions to Extend

#### session_manager.py

```python
def discover_sessions() -> list[dict]:
    """Current: Claude only. Extend to include Codex."""

def _parse_single_jsonl_entry(line: str) -> dict | list | None:
    """Current: Claude format. Add Codex event handling."""

def parse_history(session_id: str, cwd: str, limit: int = 200, offset: int = 0) -> list[dict]:
    """Current: Claude only. Add codec_history_reader parameter."""

def get_session_metadata(session_id: str) -> dict | None:
    """Current: Looks in ~/.claude/sessions/ only. Extend to Codex."""

def check_pending_ask_question(session_id: str, cwd: str) -> dict | None:
    """Current: Claude AskUserQuestion tool. No Codex equivalent yet."""

def search_history(query: str, session_id: str | None = None, 
                  cwd: str | None = None, limit: int = 50) -> list[dict]:
    """Current: All sessions. Extend to Codex."""
```

#### ws.py

```python
async def file_watcher():
    """Current: Watches JSONL for new lines (Claude format).
    
    Extend to:
    1. Detect Codex vs Claude session type
    2. Call appropriate parser for event_msg/response_item
    3. Skip Codex-specific metadata events (session_meta, turn_context)
    4. Map Codex events to Claude live_message format
    """

async def pane_watcher():
    """Current: Codex already checks tmux. No changes needed."""

async def consumer():
    """Current: For tmux sessions, handles terminal input.
    
    May need extension if Codex terminal behavior differs.
    """
```

---

## 8. DATA NORMALIZATION EXAMPLE

### Input: Codex JSONL Lines

```jsonl
{"timestamp":"2026-05-25T12:39:01.312Z","type":"event_msg","payload":{"type":"user_message","message":"hello who are you?","images":[],"local_images":[],"text_elements":[]}}
{"timestamp":"2026-05-25T12:39:04.916Z","type":"event_msg","payload":{"type":"agent_message","message":"Hello I'm Codex...","phase":"final_answer","memory_citation":null}}
```

### Output: Normalized Format

```python
# User message
{
    "role": "user",
    "content": "hello who are you?",
    "timestamp": "2026-05-25T12:39:01.312Z",
    "uuid": "<generated-from-timestamp>",  # since Codex doesn't provide UUID
}

# Agent message
{
    "role": "assistant",
    "parts": [
        {"type": "text", "text": "Hello I'm Codex..."}
    ],
    "timestamp": "2026-05-25T12:39:04.916Z",
    "uuid": "<generated-from-timestamp>",
}
```

---

## 9. PSEUDOCODE: CODEX EVENT PARSER

```python
def _parse_codex_event_msg(obj: dict) -> dict | None:
    """Parse Codex event_msg payload."""
    payload = obj.get("payload", {})
    payload_type = payload.get("type")
    timestamp = obj.get("timestamp")
    
    if payload_type == "user_message":
        return {
            "role": "user",
            "content": payload.get("message", ""),
            "timestamp": timestamp,
            "uuid": _generate_uuid_from_timestamp(timestamp),
        }
    elif payload_type == "agent_message":
        return {
            "role": "assistant",
            "parts": [
                {"type": "text", "text": payload.get("message", "")}
            ],
            "timestamp": timestamp,
            "uuid": _generate_uuid_from_timestamp(timestamp),
        }
    # Ignore: task_started, task_complete, token_count, etc.
    return None

def _parse_codex_response_item(obj: dict) -> dict | None:
    """Parse Codex response_item (structured messages)."""
    payload = obj.get("payload", {})
    if payload.get("type") != "message":
        return None
    
    role = payload.get("role")  # "user", "assistant", "developer"
    content = payload.get("content", [])
    timestamp = obj.get("timestamp")
    
    if role == "user":
        # Extract text from content blocks
        text_parts = []
        for block in content:
            if block.get("type") == "input_text":
                text_parts.append(block.get("text", ""))
        return {
            "role": "user",
            "content": "\n".join(text_parts),
            "timestamp": timestamp,
            "uuid": _generate_uuid_from_timestamp(timestamp),
        }
    elif role == "assistant":
        # Map content blocks to parts
        parts = []
        for block in content:
            if block.get("type") == "output_text":
                parts.append({"type": "text", "text": block.get("text", "")})
            # Handle other types as needed
        return {
            "role": "assistant",
            "parts": parts,
            "timestamp": timestamp,
            "uuid": _generate_uuid_from_timestamp(timestamp),
        }
    return None
```

---

## 10. IMPLEMENTATION ROADMAP

### Phase 1: Session Discovery
- [ ] Add Codex session scanning to `discover_sessions()`
- [ ] Extract metadata from `session_meta` event
- [ ] Return unified session list with `kind: "codex"` or `kind: "claude"`

### Phase 2: Message Parsing
- [ ] Add Codex event handling to `_parse_single_jsonl_entry()`
- [ ] Handle `event_msg` and `response_item` types
- [ ] Generate UUIDs for Codex messages (timestamp-based)

### Phase 3: History Reading
- [ ] Extend `parse_history()` to handle Codex JSONL structure
- [ ] Support different directory layouts

### Phase 4: WebSocket Integration
- [ ] Update `file_watcher()` to detect and parse Codex events
- [ ] Map Codex events to `live_message` format for frontend

### Phase 5: UI / Frontend
- [ ] Show session kind badge ("Claude" vs "Codex")
- [ ] Display Codex-specific metadata if available

---

## 11. POTENTIAL PITFALLS

1. **UUID Generation**: Codex doesn't provide message UUIDs. Need deterministic generation (e.g., hash of timestamp + content).

2. **Session Lifecycle**: Codex may not have process PIDs stored. Can't rely on PID for alive status — must check file recency.

3. **Message Order**: Codex includes system/context events. Need to filter these out during display.

4. **Path Scanning Performance**: Codex YYYY/MM/DD directory structure will require directory traversal. Consider caching.

5. **tmux Integration**: Codex already supports tmux. Extend existing pane_watcher logic if needed.

6. **Tool Calls**: If Codex supports tool execution like Claude, need to map tool_use/tool_result blocks from response_item.content.

---

## Summary of Key Findings

| Aspect | Codex | Claude |
|--------|-------|--------|
| **Session ID** | Filename (rollout-...-UUID) | Separate .json metadata |
| **JSONL Format** | event_msg + response_item (nested payload) | Flat per-message structure |
| **Message Types** | user_message, agent_message, task_started, etc. | "user", "assistant", system |
| **Content Encoding** | event_msg.payload.message (string) | message.content (string or array) |
| **Metadata** | session_meta + turn_context events | Per-message fields |
| **Directory** | ~/.codex/sessions/YYYY/MM/DD/ | ~/.claude/projects/<slug>/ |
| **UUID** | Not provided | Per-message UUID |
| **Process Tracking** | Filename-based | PID in metadata JSON |
| **Tool Integration** | response_item.content blocks | message.content blocks |

