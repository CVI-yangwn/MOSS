"""Append-only audit log for destructive session lifecycle operations."""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from fastapi import Request

from ..auth import CurrentUser

log = logging.getLogger("moss.session_lifecycle")

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
AUDIT_FILE = os.path.join(_ROOT, "data", "session_lifecycle_audit.jsonl")


def audit_lifecycle(action: str, user: CurrentUser | None, request: Request | None = None, **fields: Any) -> None:
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": action,
        "ownerUserId": getattr(user, "user_id", "") if user else "",
        "ownerUsername": getattr(user, "username", "") if user else "",
        "client": request.client.host if request and request.client else "",
        **fields,
    }
    try:
        os.makedirs(os.path.dirname(AUDIT_FILE), exist_ok=True)
        with open(AUDIT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    except OSError:
        log.warning("failed to write session lifecycle audit", exc_info=True)
