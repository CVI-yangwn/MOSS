#!/bin/bash
# PreCompact hook: save a handoff snapshot before Claude Code compacts context.
# This is the critical moment — the agent still has full context, but is about
# to lose it. We capture current state so a fresh session can resume cleanly.
#
# Installed via .claude/settings.local.json PreCompact matcher.
# Receives hook payload on stdin (JSON with session_id, cwd, etc).

set -e

# Read hook payload from stdin
PAYLOAD=$(cat)

# Extract session_id and cwd from payload (Claude Code provides these)
SESSION_ID=$(echo "$PAYLOAD" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('session_id',''))" 2>/dev/null || echo "")
CWD=$(echo "$PAYLOAD" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('cwd',''))" 2>/dev/null || pwd)

[ -z "$SESSION_ID" ] && exit 0

# Find MOSS port
MOSS_PORT=$(bash "$(dirname "$0")/../moss_port.sh" 2>/dev/null || echo "8601")
MOSS_URL="http://127.0.0.1:${MOSS_PORT}"

# Trigger handoff generation (MOSS reads the JSONL to build the snapshot)
http_proxy="" https_proxy="" no_proxy="127.0.0.1,localhost" \
  curl -sf --max-time 10 -X POST "${MOSS_URL}/api/handoff/${SESSION_ID}" \
  -H "Content-Type: application/json" \
  -d "{\"source_cwd\": \"${CWD}\", \"trigger\": \"pre_compact\"}" \
  >/dev/null 2>&1 || true

# Also try HTTPS port as fallback
http_proxy="" https_proxy="" no_proxy="127.0.0.1,localhost" \
  curl -skf --max-time 10 -X POST "https://127.0.0.1:8602/api/handoff/${SESSION_ID}" \
  -H "Content-Type: application/json" \
  -d "{\"source_cwd\": \"${CWD}\", \"trigger\": \"pre_compact\"}" \
  >/dev/null 2>&1 || true

exit 0
