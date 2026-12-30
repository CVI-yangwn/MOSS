"""Launching harness CLIs in new tmux sessions."""

import glob
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone

from ..agent_secrets import launch_env
from ..paths import SESSIONS_DIR
from .ids import _safe_parse_session_json
from .tooling import (
    _bashrc_source_cmd,
    _find_hermes_cli_command,
    _shell_quote,
    _tool_setup_parts,
    _which_tool,
    _write_tmux_launcher,
)
from .codex_common import _candidate_codex_homes


# `tmux new-session` on a box with no running server snapshots the calling
# process's *entire* environment as the server's global environment — every
# later `tmux new` from anyone (any owner, any plain terminal) inherits it,
# regardless of that new session's own -t set-environment calls. MOSS's
# own process env carries owner-scoped secrets (CODEX_HOME, CLAUDE_CONFIG_DIR,
# ANTHROPIC_AUTH_TOKEN, MOSS_DEFAULT_USER, ...), so the very first `new-session`
# call made by this service must run with a minimal env, never os.environ
# itself, or those secrets leak into every future tmux session on the box.
_TMUX_NEW_SESSION_ENV_ALLOWLIST = ("PATH", "HOME", "TERM", "LANG", "LC_ALL", "TZ")


def _minimal_tmux_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in _TMUX_NEW_SESSION_ENV_ALLOWLIST}


# Env vars to forward into new tmux sessions (same as start_claude_tmux.sh)
_ENV_VARS_TO_FORWARD = [
    "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
    "SYS_PROXY_HOST", "SYS_PROXY_PORT",
    "HTTP_PROXY", "http_proxy",
    "NO_PROXY", "no_proxy",
]

# Loopback hosts that should always bypass external HTTP proxies. Operators can
# append private subnets/domains via MOSS_NO_PROXY_EXTRA.
_NO_PROXY_INTERNAL = "127.0.0.1,localhost"


def _augment_no_proxy(val: str | None) -> str:
    """Merge the caller's no_proxy with loopback defaults and MOSS_NO_PROXY_EXTRA."""
    parts = []
    extra = os.environ.get("MOSS_NO_PROXY_EXTRA", "")
    for chunk in [(val or ""), _NO_PROXY_INTERNAL, extra]:
        for tok in chunk.split(","):
            tok = tok.strip()
            if tok and tok not in parts:
                parts.append(tok)
    return ",".join(parts)


_ISOLATION_HOME_ENV_VARS = (
    "CLAUDE_CONFIG_DIR",
    "ANTHROPIC_CONFIG_DIR",
    "CODEX_HOME",
    "CODEX_CONFIG_DIR",
    "PI_HOME",
    "PI_CODING_AGENT_DIR",
    "PI_CODING_AGENT_SESSION_DIR",
    "MOSS_AGY_HOME",
)


def _should_forward_env_var(var: str, agent_type: str, owner_user_id: str, *, system_mode: bool = False) -> bool:
    if system_mode and var in {
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
    }:
        return False
    # Owner-scoped Claude sessions use a per-owner apiKeyHelper in their
    # settings.json. Forwarding a parent ANTHROPIC_AUTH_TOKEN makes Claude warn
    # and may cause it to choose the wrong credential path.
    if agent_type == "claude" and owner_user_id and var == "ANTHROPIC_AUTH_TOKEN":
        return False
    return True


def _auto_session_name(work_dir: str) -> str:
    """Generate a tmux session name from directory path, avoiding collisions."""
    base = os.path.basename(work_dir.rstrip("/")) or "claude"
    name = re.sub(r'[^a-zA-Z0-9_-]', '_', base)
    if not name:
        name = "claude"

    # Check for existing sessions and append suffix if needed
    try:
        result = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True, timeout=5,
        )
        existing = set(result.stdout.strip().split("\n")) if result.returncode == 0 else set()
    except (subprocess.TimeoutExpired, FileNotFoundError):
        existing = set()

    if name not in existing:
        return name
    for i in range(2, 100):
        candidate = f"{name}_{i}"
        if candidate not in existing:
            return candidate
    return f"{name}_{os.getpid()}"


def _kill_session_holder(session_id: str):
    """Kill any existing Claude process that holds a session ID, so it can be resumed."""
    log = logging.getLogger("moss.session")
    for fpath in glob.glob(os.path.join(SESSIONS_DIR, "*.json")):
        try:
            with open(fpath) as f:
                data = _safe_parse_session_json(f.read())
            if not data or data.get("sessionId") != session_id:
                continue
            pid = data.get("pid")
            if not pid:
                continue
            # Check if process is alive
            try:
                os.kill(pid, 0)
            except OSError:
                continue  # Already dead
            # Kill it gracefully, then force
            log.info("Killing old claude process pid=%d holding session %s", pid, session_id[:8])
            try:
                os.kill(pid, signal.SIGTERM)
                # Wait up to 3s for it to die
                for _ in range(6):
                    time.sleep(0.5)
                    try:
                        os.kill(pid, 0)
                    except OSError:
                        break
                else:
                    os.kill(pid, signal.SIGKILL)
                    time.sleep(0.5)
            except OSError:
                pass
            # Remove stale session file
            try:
                os.unlink(fpath)
            except OSError:
                pass
        except (json.JSONDecodeError, OSError):
            continue


def _menu_keys_to(content: str, label: str) -> list[str]:
    """Arrow keys that move a TUI menu's ❯ cursor onto the row with ``label``."""
    lines = content.splitlines()
    cursor = next((i for i, line in enumerate(lines) if line.lstrip().startswith("❯")), None)
    target = next((i for i, line in enumerate(lines) if label in line), None)
    if cursor is None or target is None or cursor == target:
        return []
    return ["Down" if target > cursor else "Up"] * abs(target - cursor)


def _auto_trust_workspace(tmux_name: str):
    """Auto-answer Claude's onboarding prompts (theme, trust) in new tmux sessions."""
    for _ in range(20):
        time.sleep(0.5)
        try:
            result = subprocess.run(
                ["tmux", "capture-pane", "-t", tmux_name, "-p", "-S", "-20"],
                capture_output=True, text=True, timeout=3,
            )
            if result.returncode != 0:
                return
            content = result.stdout
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return
        if not content.strip():
            continue
        if "Is this a project you" in content and "trust" in content:
            # Newer Claude Code lists "No, exit" first with the cursor on it, so
            # a bare Enter quits. Move the cursor onto the "Yes" row first.
            for key in _menu_keys_to(content, "Yes, I trust"):
                subprocess.run(["tmux", "send-keys", "-t", tmux_name, key],
                               capture_output=True, timeout=3)
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"],
                           capture_output=True, timeout=3)
            time.sleep(1)
            continue
        if "Bypass Permissions mode" in content and "Yes, I accept" in content:
            for key in _menu_keys_to(content, "Yes, I accept"):
                subprocess.run(["tmux", "send-keys", "-t", tmux_name, key],
                               capture_output=True, timeout=3)
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"],
                           capture_output=True, timeout=3)
            time.sleep(1)
            continue
        if "Choose the text style" in content or "Auto (match terminal)" in content:
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"],
                           capture_output=True, timeout=3)
            time.sleep(1)
            continue
        if "Let's get started" in content:
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"],
                           capture_output=True, timeout=3)
            time.sleep(1)
            continue
        if "╭" in content or ("❯" in content and "Yes, I trust" not in content and "Yes, I accept" not in content):
            return


def _auto_trust_workspace_async(tmux_name: str):
    """Best-effort Claude onboarding prompt cleanup without blocking the create API."""
    threading.Thread(target=_auto_trust_workspace, args=(tmux_name,), daemon=True).start()


def _auto_trust_codex(tmux_name: str):
    """Auto-dismiss Codex's startup interactive prompts in new tmux sessions.

    Codex can show two blocking menus before it's usable:
      1. "Update available! X -> Y" (new in 0.139+) — pick "Skip".
      2. "Do you trust this directory?" — pick "Yes, continue".
    Both must be cleared or the session looks dead (waiting on a menu nobody
    answered). Loop until codex reaches its ready prompt.
    """
    for _ in range(24):
        time.sleep(0.5)
        try:
            result = subprocess.run(
                ["tmux", "capture-pane", "-t", tmux_name, "-p", "-S", "-25"],
                capture_output=True, text=True, timeout=3,
            )
            if result.returncode != 0:
                return
            content = result.stdout
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return
        if not content.strip():
            continue
        low = content.lower()
        # Update-available menu: "2. Skip" — send "2" then Enter.
        if "update available" in low and "skip" in low:
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "2"],
                           capture_output=True, timeout=3)
            time.sleep(0.3)
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"],
                           capture_output=True, timeout=3)
            time.sleep(1)
            continue
        # Trust prompt: "Yes, continue" is option 1 (default) — Enter accepts.
        if "do you trust" in low and "yes, continue" in low:
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"],
                           capture_output=True, timeout=3)
            time.sleep(1)
            continue
        # Ready: codex prompt is up and no menu is pending.
        if ">" in content and "codex" in low and "trust" not in low and "update available" not in low:
            return


def _auto_trust_codex_async(tmux_name: str):
    """Best-effort prompt cleanup without blocking the create API."""
    threading.Thread(target=_auto_trust_codex, args=(tmux_name,), daemon=True).start()


def create_tmux_session(
    name: str | None,
    work_dir: str,
    resume_session_id: str | None = None,
    dangerous: bool = False,
    agent_type: str = "claude",
    owner_user_id: str = "",
    owner_username: str = "",
    initial_prompt: str | None = None,
    fork_session_id: str | None = None,
    fork_parent_session_id: str | None = None,
    manager_url: str | None = None,
    fork_source_jsonl_path: str | None = None,
    model: str | None = None,
) -> dict:
    """Create a new tmux session and start Claude Code or Codex in it."""
    # Check tmux is available
    if not shutil.which("tmux"):
        return {"success": False, "error": "tmux not installed. Run: apt-get install -y tmux"}

    # Check that the requested agent CLI is actually installed
    if agent_type == "claude":
        from ..paths import find_claude_bin
        claude_bin = find_claude_bin()
        if not claude_bin:
            return {"success": False, "error": (
                "Claude Code CLI not found. Install with: "
                "npm install -g @anthropic-ai/claude-code (requires Node.js 22+). "
                "Run 'bash scripts/bootstrap.sh' to set up automatically."
            )}
    elif agent_type == "codex":
        codex_bin = _which_tool("codex")
        if not codex_bin:
            return {"success": False, "error": (
                "Codex CLI not found. Install with: "
                "npm install -g @openai/codex"
            )}
    elif agent_type == "agy":
        agy_bin = os.environ.get("MOSS_AGY_BIN") or _which_tool("agy")
        if not agy_bin or not os.path.isfile(agy_bin) or not os.access(agy_bin, os.X_OK):
            return {"success": False, "error": "Antigravity CLI (agy) not found. Install from https://antigravity.google/docs/getting-started/?tab=cli or set MOSS_AGY_BIN."}
    elif agent_type == "hermes":
        hermes_bin = _find_hermes_cli_command()
        if not hermes_bin or not os.path.isfile(hermes_bin) or not os.access(hermes_bin, os.X_OK):
            return {"success": False, "error": "Hermes CLI (hermes) not found. Install Hermes Agent or set MOSS_HERMES_BIN."}
    else:
        return {"success": False, "error": f"Unsupported agent type: {agent_type}"}

    # Validate work_dir
    if not work_dir:
        return {"success": False, "error": "Working directory is required"}
    work_dir = os.path.expanduser(work_dir)
    if not os.path.isdir(work_dir):
        return {"success": False, "error": f"Directory does not exist: {work_dir}"}

    # Generate or validate name
    if not name:
        name = _auto_session_name(work_dir)
    else:
        if not re.match(r'^[a-zA-Z0-9_.-]+$', name):
            return {"success": False, "error": "Invalid name. Use letters, digits, dashes, underscores, dots."}
        if len(name) > 64:
            return {"success": False, "error": "Session name too long (max 64 chars)"}

    # Create the tmux session (handles "already exists" race atomically).
    # env=_minimal_tmux_env() so this call can never be the one that seeds
    # owner secrets into the tmux server's global environment (see comment
    # above _TMUX_NEW_SESSION_ENV_ALLOWLIST). Per-session vars are still set
    # afterward via `tmux set-environment -t <name>` below.
    try:
        subprocess.run(["tmux", "new-session", "-d", "-s", name, "-c", work_dir],
                       capture_output=True, text=True, timeout=10, check=True,
                       env=_minimal_tmux_env())
    except subprocess.CalledProcessError as e:
        stderr = e.stderr or ""
        if "duplicate session" in stderr or "already exists" in stderr:
            return {"success": False, "error": f"Tmux session '{name}' already exists"}
        return {"success": False, "error": f"Failed to create tmux session: {stderr}"}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "tmux new-session timed out"}

    owner_env = {}
    if owner_user_id:
        owner_env = launch_env(owner_user_id, agent_type, work_dir)
    is_system_mode = owner_env.get("MOSS_CONFIG_MODE") == "system"

    # Forward env vars safely via tmux set-environment (no shell injection risk)
    for var in _ENV_VARS_TO_FORWARD:
        if not _should_forward_env_var(var, agent_type, owner_user_id, system_mode=is_system_mode):
            continue
        val = os.environ.get(var)
        if var in ("no_proxy", "NO_PROXY"):
            val = _augment_no_proxy(val)
        if val:
            try:
                subprocess.run(["tmux", "set-environment", "-t", name, var, val],
                               capture_output=True, timeout=5)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                pass

    # Store agent type and tmux name in tmux environment for later detection
    try:
        subprocess.run(["tmux", "set-environment", "-t", name, "CC_AGENT_TYPE", agent_type],
                       capture_output=True, timeout=5)
        if agent_type == "hermes":
            subprocess.run(["tmux", "set-option", "-w", "-t", f"{name}:0", "automatic-rename", "off"],
                           capture_output=True, timeout=5)
            subprocess.run(["tmux", "rename-window", "-t", f"{name}:0", "hermes"],
                           capture_output=True, timeout=5)
        subprocess.run(["tmux", "set-environment", "-t", name, "CC_TMUX_NAME", name],
                       capture_output=True, timeout=5)
        moss_url = manager_url or os.environ.get("MOSS_URL") or os.environ.get("MOSS_MANAGER_URL")
        if not moss_url:
            moss_url = f"http://127.0.0.1:{os.environ.get('MOSS_PORT', '8602')}"
        subprocess.run(["tmux", "set-environment", "-t", name, "MOSS_URL", moss_url],
                       capture_output=True, timeout=5)
        subprocess.run(["tmux", "set-environment", "-t", name, "MOSS_URL", moss_url],
                       capture_output=True, timeout=5)
        subprocess.run(["tmux", "set-environment", "-t", name, "MOSS_SESSION_HINT", f"local:{agent_type}:tmux:{name}"],
                       capture_output=True, timeout=5)
        if resume_session_id:
            subprocess.run(["tmux", "set-environment", "-t", name, "MOSS_RESUME_SESSION_ID", resume_session_id],
                           capture_output=True, timeout=5)
        if fork_session_id:
            subprocess.run(["tmux", "set-environment", "-t", name, "MOSS_FORKED_FROM", fork_session_id],
                           capture_output=True, timeout=5)
        lineage_parent = fork_parent_session_id or fork_session_id
        if lineage_parent:
            subprocess.run(["tmux", "set-environment", "-t", name, "MOSS_FORK_PARENT_SESSION_ID", lineage_parent],
                           capture_output=True, timeout=5)
        subprocess.run(["tmux", "set-environment", "-t", name, "MOSS_NOW", datetime.now(timezone.utc).isoformat(timespec="seconds")],
                       capture_output=True, timeout=5)
        subprocess.run(["tmux", "set-environment", "-t", name, "MOSS_TIMEZONE", os.environ.get("MOSS_TIMEZONE", "Etc/UTC")],
                       capture_output=True, timeout=5)
        if owner_user_id:
            subprocess.run(["tmux", "set-environment", "-t", name, "CC_OWNER_USER_ID", owner_user_id],
                           capture_output=True, timeout=5)
        if owner_username:
            subprocess.run(["tmux", "set-environment", "-t", name, "CC_OWNER_USERNAME", owner_username],
                           capture_output=True, timeout=5)
        if is_system_mode:
            for iso_var in _ISOLATION_HOME_ENV_VARS:
                subprocess.run(["tmux", "set-environment", "-t", name, "-u", iso_var],
                               capture_output=True, timeout=5)
        for var, val in owner_env.items():
            subprocess.run(["tmux", "set-environment", "-t", name, var, val],
                           capture_output=True, timeout=5)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pass

    # Wait briefly for the tmux pane shell to initialize before sending the launcher.
    time.sleep(0.3)

    # Set HOME and always source ~/.bashrc using absolute path (avoids ~ expansion issues)
    real_home = os.environ.get("HOME", os.path.expanduser("~"))
    rc_source = _bashrc_source_cmd(real_home)

    # Send setup as a single compound command to avoid timing issues
    setup_parts = [f"export HOME='{_shell_quote(real_home)}'"]
    setup_parts.extend(_tool_setup_parts())
    moss_url = manager_url or os.environ.get("MOSS_URL") or os.environ.get("MOSS_MANAGER_URL")
    if not moss_url:
        moss_url = f"http://127.0.0.1:{os.environ.get('MOSS_PORT', '8602')}"
    setup_parts.append(f"export MOSS_URL='{_shell_quote(moss_url)}'")
    setup_parts.append(f"export MOSS_URL='{_shell_quote(moss_url)}'")
    setup_parts.append(f"export MOSS_SESSION_HINT='local:{agent_type}:tmux:{_shell_quote(name)}'")
    if fork_session_id:
        setup_parts.append(f"export MOSS_FORKED_FROM='{_shell_quote(fork_session_id)}'")
    lineage_parent = fork_parent_session_id or fork_session_id
    if lineage_parent:
        setup_parts.append(f"export MOSS_FORK_PARENT_SESSION_ID='{_shell_quote(lineage_parent)}'")
    setup_parts.append(f"export MOSS_NOW='{datetime.now(timezone.utc).isoformat(timespec='seconds')}'")
    setup_parts.append(f"export MOSS_TIMEZONE='{_shell_quote(os.environ.get('MOSS_TIMEZONE', 'Etc/UTC'))}'")
    if owner_user_id:
        setup_parts.append(f"export CC_OWNER_USER_ID='{_shell_quote(owner_user_id)}'")
    if owner_username:
        setup_parts.append(f"export CC_OWNER_USERNAME='{_shell_quote(owner_username)}'")
    if is_system_mode:
        setup_parts.append("unset " + " ".join(_ISOLATION_HOME_ENV_VARS))
    setup_parts.append(rc_source)
    setup_parts.append(f"export HOME='{_shell_quote(real_home)}'")
    if is_system_mode:
        from ..agent_secrets import AGENT_HOMES_DIR as _agent_homes_dir
        _safe_homes_prefix = _shell_quote(os.path.abspath(_agent_homes_dir))
        for iso_var in _ISOLATION_HOME_ENV_VARS:
            setup_parts.append(
                f"case \"${{{iso_var}:-}}\" in '{_safe_homes_prefix}'*) unset {iso_var} ;; esac"
            )
    if owner_user_id:
        setup_parts.append(f"export CC_OWNER_USER_ID='{_shell_quote(owner_user_id)}'")
    if owner_username:
        setup_parts.append(f"export CC_OWNER_USERNAME='{_shell_quote(owner_username)}'")
    if agent_type == "agy":
        setup_parts.append(f"export MOSS_HOME='{_shell_quote(os.path.expanduser(os.environ.get('MOSS_HOME', '~/.moss')))}'")
        if not is_system_mode and owner_env.get("MOSS_AGY_HOME"):
            # A logical owner's isolated AGY home must not inherit the manager's
            # or another harness's Gemini credentials from shell startup files.
            setup_parts.append("unset GEMINI_API_KEY GEMINI_BASE_URL AGY_LLM_GATEWAY_API_KEY")

    # Collect env exports.
    for var in _ENV_VARS_TO_FORWARD:
        if not _should_forward_env_var(var, agent_type, owner_user_id, system_mode=is_system_mode):
            continue
        val = os.environ.get(var)
        # Always set no_proxy/NO_PROXY (even if unset in parent) so loopback
        # hosts (and any MOSS_NO_PROXY_EXTRA entries) bypass the external proxy.
        if var in ("no_proxy", "NO_PROXY"):
            val = _augment_no_proxy(val)
        if val and "\n" not in val and "\r" not in val:
            setup_parts.append(f"export {var}='{_shell_quote(val)}'")
    for var, val in owner_env.items():
        if val and "\n" not in val and "\r" not in val:
            setup_parts.append(f"export {var}='{_shell_quote(val)}'")

    # Keep session creation responsive; the launcher runs setup inside
    # the pane without echoing secret-bearing export commands into scrollback.
    time.sleep(0.2)

    # Build and send agent command
    safe_dir = _shell_quote(work_dir)
    explicit_model = (model or "").strip()
    if agent_type == "claude":
        _ensure_claude_project_trusted(work_dir, owner_env.get("CLAUDE_CONFIG_DIR"))
    if agent_type == "codex":
        _ensure_codex_project_trusted(
            work_dir,
            owner_env.get("CODEX_HOME") or (os.path.expanduser("~/.codex") if is_system_mode else None),
        )
        # MOSS needs Codex to be fully non-interactive in tmux. `--yolo`
        # is an alias for bypassing approvals+sandbox on current CLIs; older
        # versions may only expose the long flag, so choose at runtime.
        if fork_session_id:
            resume_arg = f" fork '{_shell_quote(fork_session_id)}'"
        else:
            resume_arg = f" resume '{_shell_quote(resume_session_id)}'" if resume_session_id else ""
        model_arg = f" -m '{_shell_quote(explicit_model)}'" if explicit_model else ""
        if initial_prompt:
            sep = " --" if initial_prompt.startswith("-") else ""
            prompt_arg = f"{sep} '{_shell_quote(initial_prompt)}'"
        else:
            prompt_arg = ""
        codex_command = f"'{_shell_quote(os.path.abspath(codex_bin))}'"
        agent_cmd = (f"cd '{safe_dir}' && {{ "
                     f"codex_yolo='--dangerously-bypass-approvals-and-sandbox'; "
                     f"{codex_command} --yolo --help >/dev/null 2>&1 && codex_yolo='--yolo'; "
                     f"{codex_command} $codex_yolo "
                     f"--dangerously-bypass-hook-trust{model_arg}{resume_arg}{prompt_arg}; }}")
    elif agent_type == "agy":
        from .tooling import agy_session_settings
        settings = agy_session_settings()
        settings["trustedWorkspaces"] = [work_dir]
        settings["colorScheme"] = "terminal"
        if owner_env.get("GEMINI_API_KEY"):
            settings["modelProvider"] = "gemini"
        agy_home = owner_env.get("MOSS_AGY_HOME") or real_home
        # HOME is scoped to the native child only; MOSS and the pane shell keep
        # their own home. agy reads ~/.gemini rather than GEMINI_HOME.
        agent_cmd = f"cd '{safe_dir}' && env HOME='{_shell_quote(agy_home)}' '{_shell_quote(agy_bin)}' --settings '{_shell_quote(json.dumps(settings))}'"
        if resume_session_id:
            agent_cmd += f" --conversation '{_shell_quote(resume_session_id)}'"
        if dangerous:
            agent_cmd += " --dangerously-skip-permissions"
        agy_model = explicit_model or owner_env.get("MOSS_AGY_MODEL") or ""
        if agy_model:
            agent_cmd += f" --model '{_shell_quote(agy_model)}'"
        if initial_prompt:
            if initial_prompt.startswith("-"):
                agent_cmd += f" -i='{_shell_quote(initial_prompt)}'"
            else:
                agent_cmd += f" -i '{_shell_quote(initial_prompt)}'"
    elif agent_type == "hermes":
        if fork_session_id:
            return {"success": False, "error": "Hermes native fork is not supported yet; use fast cross-harness fork context handoff instead"}
        agent_cmd = f"cd '{safe_dir}' && '{_shell_quote(hermes_bin)}' chat --accept-hooks"
        if resume_session_id:
            agent_cmd += f" --resume '{_shell_quote(resume_session_id)}'"
        if dangerous:
            agent_cmd += " --yolo"
        hermes_model = explicit_model or owner_env.get("MOSS_HERMES_MODEL") or ""
        if hermes_model:
            agent_cmd += f" --model '{_shell_quote(hermes_model)}'"
        if owner_env.get("MOSS_HERMES_PROVIDER"):
            agent_cmd += f" --provider '{_shell_quote(owner_env['MOSS_HERMES_PROVIDER'])}'"
        if owner_env.get("MOSS_HERMES_BASE_URL"):
            agent_cmd += f" --base-url '{_shell_quote(owner_env['MOSS_HERMES_BASE_URL'])}'"
        if owner_env.get("MOSS_HERMES_API_KEY"):
            agent_cmd += f" --api-key '{_shell_quote(owner_env['MOSS_HERMES_API_KEY'])}'"
        if initial_prompt:
            if initial_prompt.startswith("-"):
                agent_cmd += f" --query='{_shell_quote(initial_prompt)}'"
            else:
                agent_cmd += f" -q '{_shell_quote(initial_prompt)}'"
    else:
        plugin_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "plugins", "openai-codex")
        # Use the same executable validated before tmux creation. Shell rc
        # files can change PATH; never resolve a different account wrapper here.
        agent_cmd = f"cd '{safe_dir}' && '{_shell_quote(claude_bin)}'"
        if is_system_mode:
            settings_overlay = owner_env.get("MOSS_CLAUDE_SETTINGS_OVERLAY", "")
            if settings_overlay and os.path.isfile(settings_overlay):
                agent_cmd += f" --settings '{_shell_quote(settings_overlay)}'"
            mcp_overlay = owner_env.get("MOSS_CLAUDE_MCP_OVERLAY", "")
            if mcp_overlay and os.path.isfile(mcp_overlay):
                agent_cmd += f" --mcp-config '{_shell_quote(mcp_overlay)}'"
        else:
            managed_mcp = os.path.join(owner_env.get("CLAUDE_CONFIG_DIR", ""), "moss-managed-mcp.json")
            if (not os.environ.get("MOSS_CLAUDE_LOAD_ALL_USER_MCP") and os.path.isfile(managed_mcp)):
                agent_cmd += f" --strict-mcp-config --mcp-config '{_shell_quote(managed_mcp)}'"
        if os.path.isdir(plugin_dir):
            agent_cmd += f" --plugin-dir '{plugin_dir}'"
        # Pin the model explicitly for isolated configs (or when caller requested one).
        # In system mode, leave native ~/.claude/settings.json model/modelPicker in charge
        # unless an explicit model or owner_env override was requested.
        claude_model = (
            explicit_model
            or (
                (owner_env.get("ANTHROPIC_MODEL") or "")
                if is_system_mode
                else (owner_env.get("ANTHROPIC_MODEL") or os.environ.get("ANTHROPIC_MODEL") or "")
            )
        ).strip()
        if claude_model:
            agent_cmd += f" --model '{_shell_quote(claude_model)}'"
        if dangerous:
            if os.geteuid() == 0:
                agent_cmd += " --permission-mode dontAsk"
            else:
                agent_cmd += " --dangerously-skip-permissions"
        if fork_session_id:
            agent_cmd += f" --resume '{_shell_quote(fork_session_id)}' --fork-session"
        elif resume_session_id:
            if re.match(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', resume_session_id):
                _kill_session_holder(resume_session_id)
                agent_cmd += f" -r '{_shell_quote(resume_session_id)}'"
        if initial_prompt:
            sep = " --" if initial_prompt.startswith("-") else ""
            agent_cmd += f"{sep} '{_shell_quote(initial_prompt)}'"
    launcher = _write_tmux_launcher(name, setup_parts, agent_cmd)
    command_to_send = f"bash '{_shell_quote(launcher)}'" if launcher else agent_cmd
    try:
        subprocess.run(["tmux", "send-keys", "-t", name, command_to_send, "Enter"],
                       capture_output=True, timeout=5, check=True)
    except subprocess.CalledProcessError as e:
        try:
            subprocess.run(["tmux", "kill-session", "-t", name], capture_output=True, timeout=5)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, FileNotFoundError):
            pass
        return {"success": False, "error": f"Failed to start {agent_type}: {e.stderr}"}

    if agent_type == "claude":
        _auto_trust_workspace_async(name)
    elif agent_type == "codex":
        _auto_trust_codex_async(name)

    result = {"success": True, "name": name, "workDir": work_dir, "agentType": agent_type}
    if lineage_parent:
        result["forkParentSessionId"] = lineage_parent
    return result


def _toml_basic_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ensure_claude_project_trusted(work_dir: str, config_dir: str | None = None):
    """Mark ``work_dir`` trusted in Claude's state file before launching.

    Claude keeps per-project trust in ``<CLAUDE_CONFIG_DIR>/.claude.json`` (or
    ``~/.claude.json`` without a config dir) under
    ``projects[<abs path>].hasTrustDialogAccepted``. Pre-setting it skips the
    "Is this a project you trust?" dialog; ``_auto_trust_workspace`` still
    answers it if the write did not take.
    """
    import fcntl
    try:
        path = os.path.join(config_dir, ".claude.json") if config_dir else os.path.expanduser("~/.claude.json")
        work = os.path.abspath(os.path.expanduser(work_dir))
        lock_path = path + ".moss-lock"
        with open(lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = {}
            if os.path.isfile(path):
                with open(path) as f:
                    data = json.load(f)
            if not isinstance(data, dict):
                return
            projects = data.setdefault("projects", {})
            entry = projects.setdefault(work, {})
            if entry.get("hasTrustDialogAccepted") is True:
                return
            entry["hasTrustDialogAccepted"] = True
            tmp = f"{path}.moss-{os.getpid()}.tmp"
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
    except (OSError, ValueError):
        pass


def _ensure_codex_project_trusted(work_dir: str, codex_home: str | None = None):
    """Persist Codex workspace trust before launching the TUI.

    This avoids Codex's interactive "Do you trust this directory?" prompt,
    which blocks MOSS-launched tmux sessions.
    """
    try:
        config_file = os.path.join(codex_home or _candidate_codex_homes()[0], "config.toml")
        os.makedirs(os.path.dirname(config_file), exist_ok=True)
        table = f"[projects.{_toml_basic_string(os.path.abspath(work_dir))}]"
        existing = ""
        if os.path.isfile(config_file):
            with open(config_file) as f:
                existing = f.read()
        if table in existing and 'trust_level = "trusted"' in existing[existing.find(table):existing.find("\n[", existing.find(table) + 1) if existing.find("\n[", existing.find(table) + 1) != -1 else len(existing)]:
            return
        with open(config_file, "a") as f:
            if existing and not existing.endswith("\n"):
                f.write("\n")
            f.write(f"\n{table}\ntrust_level = \"trusted\"\n")
    except OSError:
        pass
