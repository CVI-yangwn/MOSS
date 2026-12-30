"""Multi-agent Merge Council (Mediator Box) orchestration service.

Supports 1 Mediator + N dynamic Members (worktree authors and/or read-only advisors)
working through coupled design divergences via:
  Phase 0: Automatic git context snapshot (common merge-base, diffs incl. dirty tree, merge-tree preview)
  Phase 1: Mediator global coupling analysis & topological cluster plan
  Phase 2: Dependency-ordered, multi-round cross-debate per coupled cluster with
           strict read-only advisory guards, counterexample confrontation, optional
           upstream reopen, and configurable deadlock tie-breaking (human or mediator)
  Phase 3: Final merge execution & test verification by the Mediator (with optional
           one-shot runtime consultation back to authors on unexpected test failures)

This module is a compatibility facade over :mod:`moss.services.council`,
where the implementation is split by concern. The original imports are kept so
the module exposes the same names; see :mod:`moss._facade` for how
patches reach the split modules.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from typing import Any

from ..event_bus import event_bus
from .orchestrator import (
    _DB_LOCK,
    _connect,
    _resolve_live_anchor_sid,
    _session_history_snapshot,
)

from .._facade import install_facade
from .council import tags, store, git_context, prompts, crud, verify, dispatch, replies, polling, actions

install_facade(__name__, (tags, store, git_context, prompts, crud, verify, dispatch, replies, polling, actions))
