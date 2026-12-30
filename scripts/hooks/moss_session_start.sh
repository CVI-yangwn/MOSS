#!/usr/bin/env bash
# SessionStart hook: record enough launch metadata for MOSS troubleshooting.
#
# Hook processes cannot export variables back into the parent agent process, so
# prompt-time context is injected by moss_prompt_context.sh. This script keeps a
# cheap audit trail that confirms the hook path is wired and MOSS is reachable.

set -u

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
INPUT="$(cat)"
if [ "${CC_AGENT_TYPE:-}" = "codex" ]; then
    printf '%s' "$INPUT" | python3 "$REPO_DIR/scripts/hooks/moss_codex_pane_binding.py" 2>/dev/null || true
fi
OUT_DIR="$HOME/.moss/session_hooks"
mkdir -p "$OUT_DIR"

SESSION_ID="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("sessionId") or d.get("session_id") or "unknown")' <<< "$INPUT" 2>/dev/null || echo unknown)"
CWD_VALUE="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("cwd") or d.get("workspaceRoot") or "")' <<< "$INPUT" 2>/dev/null || true)"
SOURCE_VALUE="$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("source") or d.get("reason") or "")' <<< "$INPUT" 2>/dev/null || true)"

# Authoritative pane -> current session_id map. Multiple Claude sessions can
# share one cwd, so MOSS cannot reliably tell which tmux pane runs which
# session UUID from /proc alone. tmux injects $TMUX_PANE into every in-pane
# process (and this hook is a child of claude), so we record the pane->uuid
# binding here, where Claude hands us the real session_id. SessionStart fires on
# new / resume / fork / clear, so this stays current across the lifecycle.
PANE_ID="${TMUX_PANE:-}"
if [ -n "$PANE_ID" ] && [ "$SESSION_ID" != "unknown" ] && [ -n "$SESSION_ID" ]; then
    PANE_DIR="$OUT_DIR/panes"
    mkdir -p "$PANE_DIR"
    PANE_ID="$PANE_ID" SESSION_ID="$SESSION_ID" CWD_VALUE="$CWD_VALUE" SOURCE_VALUE="$SOURCE_VALUE" \
        python3 - "$PANE_DIR" <<'PY' 2>/dev/null || true
import json
import os
import sys
from datetime import datetime, timezone

pane_dir = sys.argv[1]
pane_id = os.environ.get("PANE_ID", "")
# tmux pane ids look like "%139"; strip the % for a filesystem-safe name.
safe = pane_id.lstrip("%") or "unknown"
record = {
    "pane_id": pane_id,
    "session_id": os.environ.get("SESSION_ID", ""),
    "cwd": os.environ.get("CWD_VALUE", ""),
    "source": os.environ.get("SOURCE_VALUE", ""),
    "ts": datetime.now(timezone.utc).isoformat(),
}
final = os.path.join(pane_dir, f"{safe}.json")
tmp = os.path.join(pane_dir, f".{safe}.{os.getpid()}.tmp")
with open(tmp, "w", encoding="utf-8") as f:
    f.write(json.dumps(record, ensure_ascii=False))
os.replace(tmp, final)  # atomic; single writer per pane, no locking needed
PY
fi

MOSS_URL="${MOSS_URL:-}"
if [ -z "$MOSS_URL" ]; then
    MOSS_URL="$(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY no_proxy='*' bash "$REPO_DIR/scripts/moss_port.sh" 2>/dev/null || true)"
fi

SESSION_ID="$SESSION_ID" CWD_VALUE="$CWD_VALUE" MOSS_URL="$MOSS_URL" python3 - "$OUT_DIR/events.jsonl" <<'PY'
import json
import os
import sys
from datetime import datetime, timezone

path = sys.argv[1]
event = {
    "ts": datetime.now(timezone.utc).isoformat(),
    "session_id": os.environ.get("SESSION_ID", ""),
    "cwd": os.environ.get("CWD_VALUE", ""),
    "moss_url": os.environ.get("MOSS_URL", ""),
    "hook": "moss_session_start",
}
with open(path, "a", encoding="utf-8") as f:
    f.write(json.dumps(event, ensure_ascii=False) + "\n")
PY

exit 0
