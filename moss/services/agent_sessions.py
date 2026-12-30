"""Compatibility facade over :mod:`moss.services.agents`.

Unified agent session operations routed through Agent Bridge used to live in
this one module. Its original imports are kept so the module exposes the same
names; see :mod:`moss._facade` for how patches reach the split modules.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from .._facade import install_facade
from ..agent_bridge import AgentSessionCreate, default_registry
from ..agent_secrets import clear_owner_config, get_owner_config, launch_env, set_owner_config
from ..auth import CurrentUser
from ..providers import EBILL, ModelProtocol
from ..ownership import (
    can_read_session,
    can_manage_session,
    can_write_session,
    create_session_share_link,
    filter_owned,
    get_session_share_link,
    grant_session_share,
    hide_session,
    list_session_shares,
    mark_fork_family_member_ended,
    register_fork_family_member,
    remove_session_from_all_groups,
    revoke_session_share,
    session_share_key,
    set_tmux_owner,
    update_session_share,
)
from .agents import control, discovery, forks, history, model_probe, model_switch, shares

install_facade(__name__, (discovery, history, model_probe, model_switch, control, forks, shares))
