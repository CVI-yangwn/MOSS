"""Auto-discover Claude Code binary and config paths.

Replaces hardcoded paths so moss works across machines with different
Claude installations (nvm versions, install methods, HOME locations).
"""

import glob
import logging
import os
import shutil

log = logging.getLogger("moss.paths")

# ---------------------------------------------------------------------------
# Claude binary discovery
# ---------------------------------------------------------------------------

def _moss_home() -> str:
    return os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))


def _moss_tool_home() -> str:
    return os.path.expanduser(os.environ.get("MOSS_TOOL_HOME", os.path.join(_moss_home(), "tools")))


_CANDIDATE_BIN_GLOBS = [
    os.path.join(_moss_tool_home(), "npm-global", "bin", "claude"),
    os.path.join(_moss_tool_home(), "nvm", "versions", "node", "*", "bin", "claude"),
    os.path.join(_moss_tool_home(), "node", "bin", "claude"),
    os.path.expanduser("~/.nvm/versions/node/*/bin/claude"),
    os.path.expanduser("~/.local/bin/claude"),
    "/usr/local/bin/claude",
    os.path.expanduser("~/.npm-global/bin/claude"),
]


def find_claude_bin() -> str | None:
    """Find the claude CLI binary. Returns absolute path or None."""
    # 1. Env var override
    env_bin = os.environ.get("MOSS_CLAUDE_BIN") or os.environ.get("CLAUDE_BIN")
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin

    # Prefer MOSS's managed official installation over ambient corporate or
    # multi-account wrappers. Those may prompt for an unrelated login owner.
    managed = os.path.join(_moss_tool_home(), "npm-global", "bin", "claude")
    if os.path.isfile(managed) and os.access(managed, os.X_OK):
        return os.path.abspath(managed)

    # 2. Already on PATH
    on_path = shutil.which("claude")
    if on_path:
        return on_path

    # 3. Scan common install locations (globs for nvm version-agnostic match)
    for pattern in _CANDIDATE_BIN_GLOBS:
        for match in sorted(glob.glob(pattern), reverse=True):
            if os.access(match, os.X_OK):
                return match

    return None


# ---------------------------------------------------------------------------
# Claude config directory discovery
# ---------------------------------------------------------------------------

def find_claude_home() -> str:
    """Find the Claude config directory (~/.claude or equivalent).

    Returns the path (creates it if missing). Falls back to ~/.claude.
    """
    # 1. Env var override
    env_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if env_dir:
        env_dir = os.path.expanduser(env_dir)
        os.makedirs(env_dir, exist_ok=True)
        return env_dir

    # 2. Standard location
    home = os.environ.get("HOME", os.path.expanduser("~"))
    default = os.path.join(home, ".claude")
    if os.path.isdir(default):
        return default

    # 3. Scan /proc for running claude processes to infer their HOME
    inferred = _infer_claude_home_from_proc()
    if inferred:
        return inferred

    # 4. Fallback: create default
    os.makedirs(default, exist_ok=True)
    return default


def _infer_claude_home_from_proc() -> str | None:
    """Check running claude processes for their HOME to find .claude dir."""
    try:
        for pid_dir in glob.glob("/proc/[0-9]*"):
            try:
                cmdline_path = os.path.join(pid_dir, "cmdline")
                with open(cmdline_path, "rb") as f:
                    cmdline = f.read().decode("utf-8", errors="replace")
                if "claude" not in cmdline:
                    continue
                # Read environ to find HOME
                environ_path = os.path.join(pid_dir, "environ")
                with open(environ_path, "rb") as f:
                    environ_data = f.read().decode("utf-8", errors="replace")
                for entry in environ_data.split("\0"):
                    if entry.startswith("HOME="):
                        proc_home = entry[5:]
                        candidate = os.path.join(proc_home, ".claude")
                        if os.path.isdir(candidate):
                            return candidate
            except (OSError, PermissionError):
                continue
    except OSError:
        pass
    return None


# ---------------------------------------------------------------------------
# Candidate HOMEs (for multi-user / multi-HOME scanning)
# ---------------------------------------------------------------------------

def _scan_all_homes() -> bool:
    """Whether to aggregate .claude config across every user's HOME on the box.

    Default off — discovery is restricted to the current HOME. Set
    MOSS_SCAN_ALL_HOMES=1 to enable multi-user/multi-HOME aggregation.
    """
    return str(os.environ.get("MOSS_SCAN_ALL_HOMES", "0")).strip().lower() in {"1", "true", "yes", "on"}


def _build_candidate_homes() -> set[str]:
    """Collect HOME directories that may contain .claude config."""
    homes = set()
    homes.add(os.environ.get("HOME", os.path.expanduser("~")))

    # Restrict to the current HOME unless multi-HOME scanning is enabled.
    if not _scan_all_homes():
        return homes

    # Check running claude processes for different HOMEs
    try:
        for pid_dir in glob.glob("/proc/[0-9]*"):
            try:
                cmdline_path = os.path.join(pid_dir, "cmdline")
                with open(cmdline_path, "rb") as f:
                    cmdline = f.read().decode("utf-8", errors="replace")
                if "claude" not in cmdline:
                    continue
                environ_path = os.path.join(pid_dir, "environ")
                with open(environ_path, "rb") as f:
                    environ_data = f.read().decode("utf-8", errors="replace")
                for entry in environ_data.split("\0"):
                    if entry.startswith("HOME="):
                        homes.add(entry[5:])
            except (OSError, PermissionError):
                continue
    except OSError:
        pass

    return homes


def _build_candidate_claude_dirs() -> list[str]:
    """Collect Claude config dirs, including MOSS owner-scoped harness homes."""
    dirs: list[str] = []
    seen_real: set[str] = set()

    def add(path: str) -> None:
        if not path or not os.path.isdir(path):
            return
        real = os.path.realpath(path)
        if real in seen_real:
            return
        seen_real.add(real)
        dirs.append(path)

    for home in CANDIDATE_HOMES:
        add(os.path.join(home, ".claude"))

    agent_homes = os.path.expanduser(os.environ.get("MOSS_AGENT_HOMES_DIR", "~/.moss/agent_homes"))
    for path in glob.glob(os.path.join(agent_homes, "*", "claude")):
        add(path)
    # Claude sessions launched by Jarvis use their own CLAUDE_CONFIG_DIR.
    jarvis_homes = os.path.expanduser(os.environ.get("JARVIS_AGENT_HOMES_DIR", "~/.jarvis/agent_homes"))
    for path in glob.glob(os.path.join(jarvis_homes, "*", "claude")):
        add(path)

    add(CLAUDE_HOME)
    return dirs


def _build_all_dirs(subdir: str) -> list[str]:
    """Build deduplicated list of Claude subdirs across all candidate config dirs."""
    dirs = []
    seen_real: set[str] = set()
    for claude_dir in CANDIDATE_CLAUDE_DIRS:
        path = os.path.join(claude_dir, subdir)
        real = os.path.realpath(path)
        if real not in seen_real and os.path.isdir(path):
            seen_real.add(real)
            dirs.append(path)
    return dirs


# ---------------------------------------------------------------------------
# Module-level constants (populated at import time)
# ---------------------------------------------------------------------------

CLAUDE_BIN: str | None = find_claude_bin()
CLAUDE_HOME: str = find_claude_home()

SESSIONS_DIR: str = os.path.join(CLAUDE_HOME, "sessions")
PROJECTS_DIR: str = os.path.join(CLAUDE_HOME, "projects")

CANDIDATE_HOMES: set[str] = _build_candidate_homes()
CANDIDATE_CLAUDE_DIRS: list[str] = _build_candidate_claude_dirs()

ALL_SESSION_DIRS: list[str] = _build_all_dirs("sessions")
ALL_PROJECTS_DIRS: list[str] = _build_all_dirs("projects")


def get_claude_config_dirs() -> list[str]:
    """Return Claude config dirs, re-checking owner-scoped homes that may appear after startup."""
    for path in _build_candidate_claude_dirs():
        if os.path.realpath(path) not in {os.path.realpath(existing) for existing in CANDIDATE_CLAUDE_DIRS}:
            CANDIDATE_CLAUDE_DIRS.append(path)
    return CANDIDATE_CLAUDE_DIRS


def get_session_dirs() -> list[str]:
    """Return session dirs, re-checking defaults that may have appeared after startup."""
    for claude_dir in get_claude_config_dirs():
        path = os.path.join(claude_dir, "sessions")
        if os.path.isdir(path) and os.path.realpath(path) not in {os.path.realpath(existing) for existing in ALL_SESSION_DIRS}:
            ALL_SESSION_DIRS.append(path)
    if SESSIONS_DIR not in ALL_SESSION_DIRS and os.path.isdir(SESSIONS_DIR):
        ALL_SESSION_DIRS.append(SESSIONS_DIR)
    return ALL_SESSION_DIRS if ALL_SESSION_DIRS else [SESSIONS_DIR]


def get_projects_dirs() -> list[str]:
    """Return project dirs, re-checking defaults that may have appeared after startup."""
    for claude_dir in get_claude_config_dirs():
        path = os.path.join(claude_dir, "projects")
        if os.path.isdir(path) and os.path.realpath(path) not in {os.path.realpath(existing) for existing in ALL_PROJECTS_DIRS}:
            ALL_PROJECTS_DIRS.append(path)
    if PROJECTS_DIR not in ALL_PROJECTS_DIRS and os.path.isdir(PROJECTS_DIR):
        ALL_PROJECTS_DIRS.append(PROJECTS_DIR)
    return ALL_PROJECTS_DIRS if ALL_PROJECTS_DIRS else [PROJECTS_DIR]

# ---------------------------------------------------------------------------
# Startup diagnostics
# ---------------------------------------------------------------------------

if CLAUDE_BIN:
    log.info("Claude binary: %s", CLAUDE_BIN)
else:
    log.warning(
        "Claude binary not found. Searched: PATH, $CLAUDE_BIN, "
        "$MOSS_TOOL_HOME npm/nvm bins, ~/.nvm/versions/node/*/bin/claude, "
        "~/.local/bin/claude, /usr/local/bin/claude. "
        "Install with: npm install -g @anthropic-ai/claude-code"
    )

log.info("Claude config: %s", CLAUDE_HOME)
log.info("Sessions dirs: %s", ALL_SESSION_DIRS or [SESSIONS_DIR])
log.info("Projects dirs: %s", ALL_PROJECTS_DIRS or [PROJECTS_DIR])
