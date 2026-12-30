---
name: moss-session
description: Interact with moss to create, query, and control heterogeneous agent sessions across machines.
---

# CC Session - Agent Session Management Skill

Interact with moss to create, query, and control heterogeneous agent sessions across machines. Harnesses may include Claude Code, Codex, Grok, Gemini/OpenCode-style CLIs, and future adapters.

---

## Base URL

moss runs as a FastAPI service. Configure the target host:port per node.

Example: `http://{node_ip}:8082`

Owner isolation is enabled. For curl examples that access or send to sessions,
include the current session owner headers when available:

```bash
MOSS_AUTH_HEADERS=()
if [ -n "${CC_OWNER_USER_ID:-}" ] && [ -n "${CC_OWNER_USERNAME:-}" ]; then
  MOSS_AUTH_HEADERS=(-H "X-MOSS-User-Id: ${CC_OWNER_USER_ID}" -H "X-MOSS-Username: ${CC_OWNER_USERNAME}")
fi
```

---

## Available APIs

### Agent Session Discovery

```bash
# List all agent sessions on a node
curl -s http://{host}:8082/api/agent/sessions | python3 -m json.tool

# List all agent sessions through a fleet controller
curl -s http://{host}:8082/api/fleet/sessions | python3 -m json.tool
```

### Legacy Claude Session Discovery

```bash
# List all Claude Code sessions on a node
curl -s http://{host}:8082/api/sessions | python3 -m json.tool
```

Returns array of sessions:
```json
[
  {
    "sessionId": "uuid-here",
    "cwd": "/path/to/project",
    "cwdShort": "project",
    "alive": true,
    "inTmux": true,
    "hasHistory": true,
    "tmuxSession": "project"
  }
]
```

### Send Message to Session

```bash
# Send to any local harness session
curl -s -X POST http://{host}:8082/api/agent/sessions/{session_id}/send \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"message": "your prompt here"}'

# Send through controller with globalSessionId = node:harness:local_session_id
curl -s -X POST http://{host}:8082/api/fleet/sessions/{global_session_id}/send \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"message": "your prompt here"}'

# Send a prompt to a Claude Code session (async, queued)
curl -s -X POST http://{host}:8082/api/sessions/{session_id}/send \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"message": "your prompt here"}'
```

Returns: `{"status": "queued", "message": "...", "method": "tmux"}`

### Collaboration Rooms

Use rooms when multiple heterogeneous sessions should be monitored together.
Rooms are owner-scoped and work over HTTP polling; WebSocket is optional.

```bash
# Create a room
curl -s -X POST http://{host}:8082/api/collab/rooms \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"name":"rio collect"}'

# Add a session to the room
curl -s -X POST http://{host}:8082/api/collab/rooms/{room_id}/members \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"key":"local:codex:tmux:rio","sessionId":"tmux:rio","harness":"codex","title":"rio"}'

# Poll team progress
curl -s "http://{host}:8082/api/collab/rooms/{room_id}/snapshot?limit=20" \
  "${MOSS_AUTH_HEADERS[@]}" | python3 -m json.tool

# Create a shareable team view link
curl -s -X POST http://{host}:8082/api/collab/rooms/{room_id}/share-links \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"frozen":false}'
```

### Create New Session

```bash
# Create a new Claude Code session in tmux
curl -s -X POST http://{host}:8082/api/sessions \
  -H "Content-Type: application/json" \
  -d '{"name": "session-name", "workDir": "/path/to/project", "resumeSessionId": "optional-uuid"}'
```

### Kill Session

```bash
# Terminate a session
curl -s -X DELETE http://{host}:8082/api/sessions/{session_id}
```

### Session History

```bash
# Get conversation history (paginated)
curl -s "http://{host}:8082/api/sessions/{session_id}/history?limit=50&offset=0" | python3 -m json.tool
```

### Terminal Input (Direct)

```bash
# Send raw text input to session's terminal
curl -s -X POST http://{host}:8082/api/sessions/{session_id}/input \
  -H "Content-Type: application/json" \
  -d '{"text": "some input", "raw": false}'

# Send named keys (e.g., Enter, Escape, Tab)
curl -s -X POST http://{host}:8082/api/sessions/{session_id}/input \
  -H "Content-Type: application/json" \
  -d '{"keys": ["Enter"]}'
```

### Queue Management

```bash
# Get message queue status across all sessions
curl -s http://{host}:8082/api/queue | python3 -m json.tool

# Remove a queued message
curl -s -X DELETE http://{host}:8082/api/queue/{session_id}/{msg_id}

# Clear all queued messages for a session
curl -s -X DELETE http://{host}:8082/api/queue/{session_id}
```

### Check Waiting State

```bash
# Check if session is waiting for user input (permission prompt, question, etc.)
curl -s http://{host}:8082/api/sessions/{session_id}/waiting | python3 -m json.tool
```

Returns:
```json
{
  "waiting": true,
  "kind": "permission",
  "message": "Allow running npm install?",
  "choices": ["yes", "no"]
}
```

### Tmux Session Management

```bash
# List tmux sessions
curl -s http://{host}:8082/api/tmux/sessions | python3 -m json.tool

# Create tmux session
curl -s -X POST http://{host}:8082/api/tmux/sessions \
  -H "Content-Type: application/json" \
  -d '{"name": "my-session", "workDir": "/path"}'

# Kill tmux session
curl -s -X DELETE http://{host}:8082/api/tmux/sessions/{name}
```

### Skill Discovery

```bash
# List available skills for a working directory
curl -s "http://{host}:8082/api/skills?cwd=/path/to/project" | python3 -m json.tool
```

### File Browser

```bash
# List files in session's working directory
curl -s http://{host}:8082/api/files/{session_id}?path=src | python3 -m json.tool

# Get raw file content
curl -s "http://{host}:8082/api/files/{session_id}/raw?path=src/main.py"
```

### Migrate Sessions to Tmux

```bash
# Migrate all non-tmux sessions into tmux (for better management)
curl -s -X POST http://{host}:8082/api/sessions/migrate-to-tmux | python3 -m json.tool
```

---

## WebSocket (Real-time Chat)

For cross-node event awareness, prefer the MOSS meta event stream:

```
ws://{host}:8082/ws/fleet/events?user=<username>&since=<timestamp>
```

Important event fields: `type`, `globalSessionId`, `sessionId`, `harness`, `fleetNodeId`, `ownerUserId`.

For real-time streaming interaction:

```
ws://{host}:8082/ws/chat/{session_id}
```

Messages:
- Send: `{"type": "send_message", "message": "hello"}`
- Send: `{"type": "cancel"}` to interrupt
- Receive: `{"type": "streaming_start"}`, `{"type": "live_message", "message": {...}}`, `{"type": "streaming_end"}`
- Receive: `{"type": "waiting_for_input", "kind": "permission", ...}`

---

## Common Use Cases

1. **Dispatch task to remote session**: `POST /api/sessions/{id}/send` with the instruction
2. **Create session for new project**: `POST /api/sessions` with workDir
3. **Check if session needs input**: `GET /api/sessions/{id}/waiting` — auto-approve or escalate
4. **Get session output**: `GET /api/sessions/{id}/history` to see what happened
5. **Broadcast skill invocation**: send `/skill-name args` to multiple sessions

---

## Notes

- moss uses tmux as the session backend for persistence
- Messages are queued — if Claude is busy, your message waits in line
- The queue processes messages sequentially (FIFO) per session
- Maximum wait time for a single message: 10 minutes before timeout
- WebSocket provides real-time streaming; HTTP POST is fire-and-forget
