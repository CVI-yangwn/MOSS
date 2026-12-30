"""Cross-harness orchestration: delegation (#target) and builder/reviewer supervision loops.

Inspired by BytePioneer-AI/codex-host:
- Delegation: dispatch a subtask from one harness session to another (e.g. agy -> codex)
  and optionally auto-report the result back when the child completes.
- SupervisionLoop: attach a read-only reviewer (e.g. codex) to an already-running
  builder session (e.g. agy) using dual-anchor binding (sessionId + tmuxPaneId).
  When the builder finishes a turn (session.completed), MOSS packages the git diff
  and builder summary, sends it to the reviewer, parses the structured verdict, and
  either auto-sends challenges back to the builder (mode="auto") or pauses for human
  confirmation (mode="confirm").

This module is a compatibility facade over :mod:`moss.services.orchestration`,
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
import sqlite3
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from ..event_bus import event_bus

from .._facade import install_facade
from .orchestration import store, context, prompts, targets, actions, events

install_facade(__name__, (store, context, prompts, targets, actions, events))
