"""Compatibility facade over :mod:`moss.sessions`.

Session discovery, tmux control and transcript parsing used to live in this one
module. Its original imports are kept so the module exposes the same names;
see :mod:`moss._facade` for how patches reach the split modules.
"""

import hashlib
import json
import logging
import os
import re
import sys
import fcntl
import shutil
import signal
import glob
import sqlite3
import subprocess
import threading
import time
import uuid as uuid_mod
from datetime import datetime, timezone
from pathlib import Path

from ._facade import install_facade
from .agent_secrets import launch_env, owner_harness_home
from .session_status import claude_status, codex_status
from .paths import (
    SESSIONS_DIR, PROJECTS_DIR,
    ALL_SESSION_DIRS, ALL_PROJECTS_DIRS,
    CANDIDATE_HOMES,
    get_claude_config_dirs, get_session_dirs, get_projects_dirs,
)
from .sessions import (
    claude_discovery,
    claude_history,
    codex_common,
    codex_discovery,
    codex_history,
    codex_owner,
    ids,
    pane_state,
    processes,
    skills,
    tmux_input,
    tmux_launch,
    tmux_sessions,
    tooling,
)

install_facade(__name__, (
    ids, tooling, processes, claude_history, claude_discovery, pane_state, tmux_input,
    tmux_sessions, tmux_launch, codex_common, codex_history, codex_discovery, codex_owner,
    skills,
))
