"""Record a Codex hook's exact current session for its tmux pane."""

import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path


UUID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
pane_id = os.environ.get("TMUX_PANE", "")
if not re.fullmatch(r"%[0-9]+", pane_id):
    sys.exit(0)

try:
    payload = json.load(sys.stdin)
except (ValueError, OSError):
    sys.exit(0)
session_id = payload.get("sessionId") or payload.get("session_id")
if not isinstance(session_id, str) or not UUID.fullmatch(session_id):
    sys.exit(0)

directory = Path.home() / ".moss" / "session_hooks" / "codex_panes"
directory.mkdir(parents=True, exist_ok=True)
target = directory / f"{pane_id[1:]}.json"
temporary = directory / f".{pane_id[1:]}.{os.getpid()}.tmp"
record = {
    "pane_id": pane_id,
    "session_id": session_id,
    "codex_home": os.path.realpath(os.environ.get("CODEX_HOME") or str(Path.home() / ".codex")),
    "ts": datetime.now(timezone.utc).isoformat(),
}
try:
    temporary.write_text(json.dumps(record), encoding="utf-8")
    os.replace(temporary, target)
finally:
    temporary.unlink(missing_ok=True)
