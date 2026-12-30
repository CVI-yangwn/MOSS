"""Session id validation and Claude project slugs."""

import json
import re


# Strict session ID pattern (UUID4 format)
_SESSION_ID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def _validate_session_id(session_id: str) -> bool:
    """Validate session_id is a proper UUID to prevent path traversal."""
    return isinstance(session_id, str) and bool(_SESSION_ID_RE.match(session_id))


def _looks_like_session_uuid(value: str | None) -> bool:
    return isinstance(value, str) and bool(_SESSION_ID_RE.match(value.strip()))


def cwd_to_slug(cwd: str) -> str:
    """Convert CWD path to project directory slug (/, _ and . -> -).

    Claude Code slugifies dots too, so ``/.claude/worktrees/x`` becomes
    ``--claude-worktrees-x``. Dropping the dot replacement pointed MOSS at a
    non-existent projects dir for any dot-segment cwd (git worktrees under
    .claude/worktrees, any .dir), making their history show empty.
    """
    return cwd.replace("/", "-").replace("_", "-").replace(".", "-")


def _safe_parse_session_json(content: str) -> dict | None:
    """Parse session JSON, handling files with appended data."""
    content = content.strip()
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        try:
            decoder = json.JSONDecoder()
            obj, _ = decoder.raw_decode(content)
            return obj
        except (json.JSONDecodeError, ValueError):
            return None
