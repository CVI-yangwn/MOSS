"""Tolerant extraction of tagged JSON blocks from agent replies."""

from __future__ import annotations

import json
import re
from typing import Any


# ---------------------------------------------------------------------------
# Structured tag JSON extraction (tolerant across heterogeneous harnesses)
# ---------------------------------------------------------------------------

def _try_parse_json_object(body: str) -> dict[str, Any] | None:
    body = body.strip()
    # Strip optional markdown code fences inside the tag
    body = re.sub(r"^```(?:json)?\s*", "", body, flags=re.I)
    body = re.sub(r"\s*```$", "", body)
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    # Fallback: locate outermost {...}
    start = body.find("{")
    end = body.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(body[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return None
    return None


def extract_tagged_json(text: str, tag: str) -> dict[str, Any] | None:
    """Extract and parse a JSON object inside ``<TAG>...</TAG>``.

    Scans from the last closing tag backwards and tries the innermost opening
    ``<TAG>`` first so earlier prose mentioning ``<TAG>`` (e.g. inline code
    `` `<MOSS_MEMBER_STANCE>` ``) cannot hijack the real JSON block.
    """
    if not text:
        return None
    open_re = re.compile(rf"<{re.escape(tag)}>", re.I)
    close_re = re.compile(rf"</{re.escape(tag)}>", re.I)
    opens = [m.end() for m in open_re.finditer(text)]
    closes = [m.start() for m in close_re.finditer(text)]
    if not opens or not closes:
        return None
    for close_pos in reversed(closes):
        for open_end in reversed(opens):
            if open_end > close_pos:
                continue
            parsed = _try_parse_json_object(text[open_end:close_pos])
            if parsed is not None:
                return parsed
    return None
