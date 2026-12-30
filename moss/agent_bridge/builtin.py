"""Compatibility facade over :mod:`moss.agent_bridge.harnesses`.

The built-in harness adapters backed by the existing session manager used to
live in this one module. The original imports are kept so the module exposes
the same names; see :mod:`moss._facade` for how patches reach the split
modules.
"""

from __future__ import annotations

import os
import copy
import hashlib
import json
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .base import (
    AgentCapabilities,
    AgentSession,
    AgentSessionCreate,
    AgentSessionHistory,
    AgentSessionStatus,
    HarnessResult,
)
from ..sessions.claude_discovery import (
    _find_session_tmux_pane,
    discover_sessions,
    get_session_metadata,
    kill_session,
)
from ..sessions.codex_discovery import (
    _codex_tail_info,
    discover_codex_sessions,
    find_codex_tmux_for_session,
    get_codex_session_metadata,
)
from ..sessions.tmux_launch import _minimal_tmux_env, create_tmux_session
from ..sessions.ids import _validate_session_id
from ..sessions.pane_state import check_tmux_idle, check_tmux_waiting
from ..sessions.processes import is_pid_alive
from ..sessions.tmux_sessions import kill_tmux_session, list_tmux_sessions
from ..sessions.codex_history import parse_codex_history
from ..sessions.claude_history import parse_history
from ..sessions.codex_owner import prepare_codex_owner_history
from ..sessions.tmux_input import send_terminal_input, send_tmux_prompt
from ..sessions.tooling import (
    _shell_quote,
    _tool_setup_parts,
    _node_cli_command,
    _write_tmux_launcher,
)
from ..agent_secrets import ensure_owner_harness_home
from ..core.state import ensure_tmux_processor, tmux_queue_add
from ..services.codex_recovery import claude_transient_recovery, codex_429_recovery

from .._facade import install_facade
from .harnesses import common, discovery, claude, codex, grok

install_facade(
    __name__,
    (common, discovery, claude, codex, grok),
    live=("_PROC_CHILDREN_CACHE",),
)
