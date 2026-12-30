#!/usr/bin/env python3
"""MOSS — Codex config writer (mirrors the Claude settings setup).

Writes $CODEX_HOME/auth.json + $CODEX_HOME/config.toml (default: ~/.codex) so
the Codex CLI can talk to the ebill gateway out of the box. Idempotent: skips
an existing config unless --force is passed.

Credentials come from (in priority order):
  1. CLI flags --base-url / --api-key
  2. env vars CODEX_BASE_URL / CODEX_API_KEY
  3. encrypted secrets store ($MOSS_HOME/secrets.enc) keys CODEX_BASE_URL / CODEX_API_KEY
  4. OPENAI_API_KEY from env/secrets as API key fallback
  5. built-in ebill defaults (base url only; key has no default)

Usage:
  python3 scripts/setup_codex.py            # write if missing
  python3 scripts/setup_codex.py --force    # overwrite
"""

import json
import os
import re
import sys

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from moss.providers import EBILL, ModelProtocol

CODEX_DIR = os.path.expanduser(os.environ.get("CODEX_HOME") or os.environ.get("CODEX_CONFIG_DIR") or "~/.codex")
AUTH_FILE = os.path.join(CODEX_DIR, "auth.json")
CONFIG_FILE = os.path.join(CODEX_DIR, "config.toml")
VERSION_FILE = os.path.join(CODEX_DIR, "version.json")
HOOKS_FILE = os.path.join(CODEX_DIR, "hooks.json")

# Hook scripts live next to this script.
_HOOKS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hooks")
_BLOCK_RM_CODEX = os.path.join(_HOOKS_DIR, "block_rm_codex.sh")
_MOSS_BASH_GUARD = os.path.join(_HOOKS_DIR, "moss_bash_guard.sh")
_MOSS_PROMPT_CONTEXT = os.path.join(_HOOKS_DIR, "moss_prompt_context.sh")
_MOSS_SESSION_START = os.path.join(_HOOKS_DIR, "moss_session_start.sh")

DEFAULT_BASE_URL = EBILL.openai_base_url
DEFAULT_MODEL = "gpt-5.5"
PROVIDER = EBILL.provider_id


def _load_from_secrets(key: str) -> str:
    """Best-effort read from the encrypted secrets store."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import secrets_manager
        return secrets_manager.load_secrets().get(key, "") or ""
    except Exception:
        return ""


def _resolve(flag_val: str, env_key: str, default: str = "") -> str:
    if flag_val:
        return flag_val
    if os.environ.get(env_key):
        return os.environ[env_key]
    from_secrets = _load_from_secrets(env_key)
    if from_secrets:
        return from_secrets
    return default


def _resolve_api_key(flag_val: str) -> str:
    for key in ("CODEX_API_KEY", "OPENAI_API_KEY"):
        val = _resolve(flag_val if key == "CODEX_API_KEY" else "", key, "")
        if val:
            return val
    return ""


def _render_config(base_url: str, model: str, api_key: str = "") -> str:
    provider_block = (
        f"[model_providers.{PROVIDER}]\n"
        f'name = "{PROVIDER}"\n'
        f'base_url = "{base_url}"\n'
        f'wire_api = "{EBILL.codex_wire_api(ModelProtocol.OPENAI_RESPONSES)}"\n'
        f"requires_openai_auth = true\n"
        f"request_max_retries = 4\n"
        f"stream_max_retries = 10\n"
    )
    return (
        f'model_provider = "{PROVIDER}"\n'
        f'preferred_auth_method = "apikey"\n'
        f'model = "{model}"\n'
        f'approval_policy = "never"\n'
        f'sandbox_mode = "danger-full-access"\n'
        f"\n"
        f"[hooks]\n"
        f'hooks = "./hooks.json"\n'
        f"\n"
        + provider_block
    )


def _preserve_project_trust_blocks() -> str:
    """Carry forward [projects."..."] trust blocks when rewriting config.toml."""
    if not os.path.isfile(CONFIG_FILE):
        return ""
    try:
        text = open(CONFIG_FILE).read()
    except OSError:
        return ""
    blocks = []
    pattern = re.compile(r'(?ms)^\[projects\.[^\n]+\]\n.*?(?=^\[|\Z)')
    for match in pattern.finditer(text):
        block = match.group(0).strip()
        if 'trust_level = "trusted"' in block:
            blocks.append(block)
    return ("\n\n" + "\n\n".join(blocks) + "\n") if blocks else ""


def _ensure_noninteractive_config(base_url: str, model: str):
    """Ensure existing config has MOSS's no-prompt Codex defaults."""
    if os.path.isfile(CONFIG_FILE):
        try:
            text = open(CONFIG_FILE).read()
        except OSError:
            return
    else:
        text = _render_config(base_url, model)

    def upsert_line(src: str, key: str, line: str) -> str:
        if re.search(rf"(?m)^{re.escape(key)}\s*=", src):
            return re.sub(rf"(?m)^{re.escape(key)}\s*=.*$", line, src, count=1)
        return line + "\n" + src

    text = upsert_line(text, "approval_policy", 'approval_policy = "never"')
    text = upsert_line(text, "sandbox_mode", 'sandbox_mode = "danger-full-access"')

    if re.search(r"(?m)^\[hooks\]\s*$", text):
        hooks_match = re.search(r"(?ms)^\[hooks\]\s*\n.*?(?=^\[|\Z)", text)
        if hooks_match and not re.search(r"(?m)^hooks\s*=", hooks_match.group(0)):
            start, end = hooks_match.span()
            block = hooks_match.group(0).rstrip() + '\nhooks = "./hooks.json"\n'
            text = text[:start] + block + text[end:]
    else:
        text = text.rstrip() + '\n\n[hooks]\nhooks = "./hooks.json"\n'

    try:
        with open(CONFIG_FILE, "w") as f:
            f.write(text)
    except OSError:
        return


def _write_hooks():
    """Write ~/.codex/hooks.json wiring MOSS PreToolUse/UserPrompt hooks."""
    hooks = {
        "hooks": {
            "SessionStart": [
                {"hooks": [{"type": "command", "command": f"bash {_MOSS_SESSION_START}"}]}
            ],
            "UserPromptSubmit": [
                {"hooks": [{"type": "command", "command": f"bash {_MOSS_PROMPT_CONTEXT}", "timeout": 5}]}
            ],
            "PreToolUse": [
                {"matcher": "Bash",
                 "hooks": [
                     {"type": "command", "command": f"bash {_BLOCK_RM_CODEX}"},
                     {"type": "command", "command": f"MOSS_HOOK_CODEX=1 bash {_MOSS_BASH_GUARD}"},
                 ]}
            ]
        }
    }
    with open(HOOKS_FILE, "w") as f:
        json.dump(hooks, f, indent=2)


def _suppress_update_nag():
    """Pre-dismiss Codex's "Update available" startup menu.

    Codex 0.139+ shows a blocking "Update available X -> Y" menu on launch; if
    nobody answers it the tmux session looks dead. version.json holds the
    update-check cache — setting dismissed_version == latest_version makes Codex
    skip the nag. We merge into any existing file (Codex rewrites latest_version
    when it next checks, but dismissed_version persists)."""
    try:
        data = {}
        if os.path.isfile(VERSION_FILE):
            try:
                data = json.load(open(VERSION_FILE))
            except (ValueError, OSError):
                data = {}
        latest = data.get("latest_version") or "9999.0.0"
        data["latest_version"] = latest
        data["dismissed_version"] = latest
        with open(VERSION_FILE, "w") as f:
            json.dump(data, f)
        print(f"[setup_codex] Update nag suppressed (dismissed_version={latest}) in {VERSION_FILE}")
    except OSError:
        pass


def main(argv: list[str]) -> int:
    force = "--force" in argv
    base_url = EBILL.openai_api_root(
        _resolve(_flag(argv, "--base-url"), "CODEX_BASE_URL", DEFAULT_BASE_URL)
    )
    api_key = _resolve_api_key(_flag(argv, "--api-key"))
    model = _resolve(_flag(argv, "--model"), "CODEX_MODEL", DEFAULT_MODEL)

    os.makedirs(CODEX_DIR, exist_ok=True)
    # Always suppress startup nags + trust hook config, even without credentials.
    # Otherwise a later MOSS-launched Codex can block on an interactive menu.
    _suppress_update_nag()
    _write_hooks()
    _ensure_noninteractive_config(base_url, model)

    if not api_key:
        print("[setup_codex] No Codex/OpenAI/API key (flag/env/secrets) — skipping; "
              f"Codex will fall back to its login screen. Refreshed {HOOKS_FILE} "
              f"and suppressed update nag.", file=sys.stderr)
        return 0

    if os.path.isfile(CONFIG_FILE) and os.path.isfile(AUTH_FILE) and not force:
        print(f"[setup_codex] Config already present at {CODEX_DIR} (use --force to overwrite). no-prompt config + hooks.json refreshed.")
        return 0

    with open(AUTH_FILE, "w") as f:
        json.dump({"OPENAI_API_KEY": api_key}, f)
    os.chmod(AUTH_FILE, 0o600)

    project_trust_blocks = _preserve_project_trust_blocks()
    with open(CONFIG_FILE, "w") as f:
        f.write(_render_config(base_url, model, api_key))
        f.write(project_trust_blocks)

    print(f"[setup_codex] Wrote {AUTH_FILE} + {CONFIG_FILE} + {HOOKS_FILE} "
          f"(provider={PROVIDER}, base={base_url}, model={model}, sandbox=off, rm-fenced)")
    return 0


def _flag(argv: list[str], name: str) -> str:
    """Parse --name value or --name=value."""
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return ""


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
