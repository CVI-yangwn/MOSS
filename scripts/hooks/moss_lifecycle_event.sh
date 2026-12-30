#!/usr/bin/env bash
# Lifecycle hook -> MOSS: tell it what the agent just did.
#
#   moss_lifecycle_event.sh <Event> [harness]
#
#   Event    Stop | UserPromptSubmit | SessionStart   (the CLI's own hook event name)
#   harness  claude | codex | agy | hermes   (defaults to $CC_AGENT_TYPE)
#
# The harness is passed explicitly by each registration because $CC_AGENT_TYPE is a
# tmux *session*-level variable that can be stale for a window running another CLI.
#
# The CLI hands us its hook payload on stdin. We add the pane / owner identity from
# the environment and POST it to the local MOSS (POST /api/hooks/lifecycle).
#
# Contract: nothing on stdout/stderr (nothing is injected into the model context),
# never blocks the agent, never fails the turn. Exception: agy parses hook stdout as
# protojson, so for agy we always answer with the valid no-op object ``{}``.

set -u

EVENT="${1:-}"
HARNESS="${2:-${CC_AGENT_TYPE:-}}"

finish() {
    [ "$HARNESS" = "agy" ] && printf '{}'
    exit 0
}

# Hook payloads can be large (Hermes ships the whole conversation); keep them out of
# the environment (execve caps a single variable at 128 KiB) by going through a file.
INPUT_FILE="$(mktemp 2>/dev/null || echo /dev/null)"
cat > "$INPUT_FILE"
trap '[ "$INPUT_FILE" = /dev/null ] || rm -f "$INPUT_FILE"' EXIT
[ -n "$EVENT" ] || finish
# Without a tmux pane there is no window to name; headless runs are tracked elsewhere.
[ -n "${TMUX_PANE:-}" ] || finish

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BASE="${MOSS_URL:-}"
PORT="$(printf '%s' "$BASE" | sed -nE 's#^https?://[^/:]+:([0-9]+).*#\1#p')"
if [ -n "$PORT" ]; then
    URL="http://127.0.0.1:${PORT}"
else
    URL="$(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY no_proxy='*' bash "$REPO_DIR/scripts/moss_port.sh" 2>/dev/null || true)"
fi
[ -n "$URL" ] || finish

BODY="$(EVENT="$EVENT" HARNESS="$HARNESS" INPUT_FILE="$INPUT_FILE" python3 - <<'PY' 2>/dev/null
import json
import os

try:
    with open(os.environ["INPUT_FILE"], encoding="utf-8") as handle:
        data = json.loads(handle.read() or "{}")
except Exception:
    data = {}
if not isinstance(data, dict):
    data = {}


def trim(value, depth=0):
    """Drop bulk (full conversation copies) and cap long strings: we only need ids and a summary."""
    if isinstance(value, dict):
        return {k: trim(v, depth + 1) for k, v in value.items()
                if k not in ("conversation_history", "messages", "tool_input", "tool_result")}
    if isinstance(value, list):
        return [trim(v, depth + 1) for v in value[:20]]
    if isinstance(value, str) and len(value) > 8000:
        return value[:8000]
    return value


data = trim(data)
data["hook_event_name"] = data.get("hook_event_name") or data.get("hookEventName") or os.environ["EVENT"]
data["harness"] = os.environ.get("HARNESS", "")
data["tmux_pane"] = os.environ.get("TMUX_PANE", "")
data["owner_user_id"] = os.environ.get("CC_OWNER_USER_ID", "")
data["owner_username"] = os.environ.get("CC_OWNER_USERNAME", "")
print(json.dumps(data))
PY
)"
[ -n "$BODY" ] || finish

post() {
    env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY no_proxy='*' \
        curl -fsS -m 3 -X POST -H 'Content-Type: application/json' \
        --data-binary "$BODY" "$URL/api/hooks/lifecycle" >/dev/null 2>&1
}

if [ "${MOSS_HOOK_SYNC:-0}" = "1" ]; then
    post || true
else
    # Detach so the agent never waits on the network.
    ( post || true ) >/dev/null 2>&1 &
fi
finish
