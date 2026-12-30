"""Locating harness CLIs and writing private tmux launchers."""

import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid as uuid_mod
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _shell_quote(val: str) -> str:
    """Escape a string for safe use inside single quotes in shell."""
    return val.replace("'", "'\\''")


def _bashrc_source_cmd(real_home: str | None = None) -> str:
    """Return a bash snippet that sources ~/.bashrc when present."""
    home = real_home or os.environ.get("HOME", os.path.expanduser("~"))
    quoted = _shell_quote(os.path.join(home, ".bashrc"))
    return f"[ -f '{quoted}' ] && source '{quoted}' 2>/dev/null || true"


def _moss_home() -> str:
    return os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))


def _moss_tool_home() -> str:
    return os.path.expanduser(os.environ.get("MOSS_TOOL_HOME", os.path.join(_moss_home(), "tools")))


def _tool_bin_paths() -> list[str]:
    tool_home = _moss_tool_home()
    paths = [
        os.path.join(tool_home, "npm-global", "bin"),
        os.path.join(tool_home, "bin"),
        os.path.join(tool_home, "node", "bin"),
    ]
    nvm_versions = os.path.join(tool_home, "nvm", "versions", "node")
    if os.path.isdir(nvm_versions):
        for version in sorted(os.listdir(nvm_versions), reverse=True):
            paths.append(os.path.join(nvm_versions, version, "bin"))
    return paths


def _tool_search_path() -> str:
    seen: set[str] = set()
    parts: list[str] = []
    for path in _tool_bin_paths() + os.environ.get("PATH", "").split(os.pathsep):
        if not path or path in seen:
            continue
        seen.add(path)
        parts.append(path)
    return os.pathsep.join(parts)


def _which_tool(name: str) -> str | None:
    try:
        return shutil.which(name, path=_tool_search_path())
    except TypeError:
        # Some tests monkeypatch shutil.which with the one-argument shape.
        return shutil.which(name)


def _tool_setup_parts() -> list[str]:
    moss_home = _moss_home()
    tool_home = _moss_tool_home()
    env_file = os.path.join(moss_home, "env.sh")
    path_prefix = ":".join(_tool_bin_paths())
    return [
        f"export MOSS_HOME='{_shell_quote(moss_home)}'",
        f"[ -f '{_shell_quote(env_file)}' ] && source '{_shell_quote(env_file)}' 2>/dev/null || true",
        f"[ -n \"${{MOSS_TOOL_HOME:-}}\" ] || export MOSS_TOOL_HOME='{_shell_quote(tool_home)}'",
        "[ -n \"${NVM_DIR:-}\" ] || export NVM_DIR=\"$MOSS_TOOL_HOME/nvm\"",
        "[ -s \"$NVM_DIR/nvm.sh\" ] && source \"$NVM_DIR/nvm.sh\" 2>/dev/null || true",
        f"export PATH='{_shell_quote(path_prefix)}':\"$PATH\"",
    ]


def _node_cli_command(cli: str) -> str:
    node = _which_tool("node")
    if not node:
        raise RuntimeError("Node executable missing; run bootstrap first")
    return f"'{_shell_quote(os.path.abspath(node))}' '{_shell_quote(str(cli))}'"


def find_hermes_bin() -> str | None:
    override = os.environ.get("MOSS_HERMES_BIN", "").strip()
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override
    found = shutil.which("hermes")
    if found and os.path.isfile(found) and os.access(found, os.X_OK):
        return found
    for candidate in (
        os.path.expanduser("~/.local/bin/hermes"),
        os.path.expanduser("~/.hermes/hermes-agent/.hermes/bin/hermes"),
        "/usr/local/bin/hermes",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def agy_session_settings() -> dict:
    """Override this session's status line without editing user settings.json."""
    script = REPO_ROOT / "scripts" / "moss_agy_statusline.py"
    return {
        "statusLine": {
            "type": "command",
            "enabled": True,
            "command": shlex.join([sys.executable, str(script)]),
            "stack_with_default": True,
        }
    }


def _find_hermes_cli_command() -> str | None:
    return find_hermes_bin()


def _write_tmux_launcher(tmux_name: str, setup_parts: list[str], agent_cmd: str) -> str | None:
    """Write a private launcher so secrets do not appear in tmux scrollback."""
    try:
        launch_dir = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "launchers")
        os.makedirs(launch_dir, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", tmux_name)[:80] or "session"
        path = os.path.join(launch_dir, f"{safe_name}-{uuid_mod.uuid4().hex[:8]}.sh")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
        with os.fdopen(fd, "w") as f:
            f.write("#!/usr/bin/env bash\n")
            f.write("set +o history 2>/dev/null || true\n")
            for part in setup_parts:
                f.write(part + "\n")
            f.write("rm -f \"$0\" 2>/dev/null || true\n")
            f.write(agent_cmd + "\n")
        os.chmod(path, 0o700)
        return path
    except OSError:
        return None
