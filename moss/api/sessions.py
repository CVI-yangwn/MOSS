"""Compatibility facade over :mod:`moss.api.session_routes`.

Session CRUD, tmux management and related routes used to live in this one
module. The parts register on one shared ``router`` and are imported in their
original order, so routes keep their registration (and matching) order. The
original imports are kept so the module exposes the same names; see
:mod:`moss._facade` for how patches reach the split modules.
"""

import asyncio
import hashlib
import json
import logging
import os
import shlex
import subprocess
import time

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from .._facade import install_facade
from ..auth import CurrentUser, current_user
from ..ownership import (
    can_manage_session, can_read_session, can_write_session,
    filter_owned, owns_tmux, set_tmux_owner,
    hide_session, claim_agent_session, claim_tmux,
)
from ..sessions.claude_discovery import (
    discover_sessions,
    get_session_metadata,
    kill_session,
    _find_session_tmux_pane,
)
from ..sessions.claude_history import parse_history, rewind_session, search_history
from ..sessions.tmux_sessions import list_tmux_sessions, kill_tmux_session, capture_tmux_session
from ..sessions.tmux_launch import create_tmux_session, _minimal_tmux_env
from ..sessions.ids import _validate_session_id
from ..sessions.skills import discover_skills
from ..sessions.pane_state import check_tmux_waiting, check_tmux_pane_auto_chat_ready
from ..sessions.tmux_input import send_terminal_input, send_terminal_keys, send_tmux_prompt
from ..sessions.codex_discovery import (
    discover_codex_sessions,
    find_codex_tmux_for_session,
    get_codex_session_metadata,
)
from ..sessions.codex_history import parse_codex_history
from ..sessions.codex_owner import prepare_codex_owner_history
from ..sessions.processes import tmux_has_live_agent_process
from ..claude_bridge import stream_claude_response, get_session_lock
from ..core.state import (
    background_tasks, queue_tracker,
    tmux_queue_add, tmux_queue_clear, ensure_tmux_processor,
    check_pane_error,
)
from ..services.agents.discovery import (
    clear_agent_session_cache,
    get_agent_session,
    list_agent_sessions as list_bridge_agent_sessions,
    list_tmux_agent_sessions,
)
from ..services.agents.history import get_agent_history
from ..services.agents.model_probe import probe_harness_models
from ..services.agents.model_switch import hot_switch_agent_model
from ..services.session_lifecycle_audit import audit_lifecycle
from ..agent_secrets import get_owner_config, launch_env, set_owner_config
from .session_routes import common, claude, tmux, models, workspace, codex  # registration order

install_facade(__name__, (common, claude, tmux, models, workspace, codex))
