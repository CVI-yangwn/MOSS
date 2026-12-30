"""Per-owner agent credentials and launch environments.

This is a MOSS product-level isolation layer. It keeps each logical
owner's harness credentials out of global shell/tmux env, then injects only the
matching values when a session is created.
"""

from __future__ import annotations

import ast
import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Iterable

from moss.providers.ebill import EBILL, ModelProtocol


SECRETS_DIR = os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))
SECRETS_FILE = os.path.join(SECRETS_DIR, "agent_secrets.enc")
AGENT_HOMES_DIR = os.path.expanduser(os.environ.get("MOSS_AGENT_HOMES_DIR", os.path.join(SECRETS_DIR, "agent_homes")))
REPO_ROOT = Path(__file__).resolve().parents[1]
OWNER_SKILL_SOURCES = (
    # Only the user's own local skills (~/.claude/skills); repo-bundled skills
    # are no longer auto-linked into owner homes.
    os.path.expanduser(os.environ.get("MOSS_LOCAL_SKILLS_DIR", "~/.claude/skills")),
)
GLOBAL_CLAUDE_SETTINGS = os.path.expanduser("~/.claude/settings.json")
GLOBAL_CLAUDE_SKILLS = os.path.expanduser("~/.claude/skills")
GLOBAL_CODEX_SKILLS = os.path.expanduser("~/.agents/skills")

HARNESS_KEYS = {
    "claude": ("base_url", "api_key", "model", "context_window"),
    "codex": ("base_url", "api_key", "model", "provider"),
    "agy": ("api_key", "model"),
    "hermes": ("base_url", "api_key", "model", "provider"),
}

DEFAULTS = {
    "claude": {},
    "codex": {},
}


def _derive_key() -> bytes:
    seed = f"{os.getuid()}:{os.path.expanduser('~')}:moss_agent_secrets_v1"
    return hashlib.sha256(seed.encode()).digest()


def _xor_crypt(data: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


def _empty() -> dict[str, Any]:
    return {"owners": {}}


def _load() -> dict[str, Any]:
    if not os.path.isfile(SECRETS_FILE):
        return _empty()
    try:
        with open(SECRETS_FILE, "rb") as f:
            encrypted = base64.b64decode(f.read())
        data = json.loads(_xor_crypt(encrypted, _derive_key()).decode())
        if not isinstance(data, dict):
            return _empty()
        data.setdefault("owners", {})
        return data
    except Exception:
        return _empty()


def _save(data: dict[str, Any]) -> None:
    os.makedirs(SECRETS_DIR, exist_ok=True)
    plaintext = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode()
    encrypted = _xor_crypt(plaintext, _derive_key())
    tmp = SECRETS_FILE + ".tmp"
    with open(tmp, "wb") as f:
        f.write(base64.b64encode(encrypted))
    os.chmod(tmp, 0o600)
    os.replace(tmp, SECRETS_FILE)


def _owner_slug(owner_user_id: str) -> str:
    digest = hashlib.sha256((owner_user_id or "user:shared").encode()).hexdigest()[:12]
    label = re.sub(r"[^A-Za-z0-9_.-]+", "_", owner_user_id or "shared").strip("._-")[:40] or "shared"
    return f"{label}-{digest}"


def _toml_string(value: str) -> str:
    return json.dumps(str(value))


def _redacted(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return value[:4] + "..." + value[-4:]


def _looks_redacted(value: str) -> bool:
    return value == "***" or "..." in value


def list_owner_config(owner_user_id: str) -> dict[str, dict[str, Any]]:
    owner = _load().get("owners", {}).get(owner_user_id, {})
    result: dict[str, dict[str, Any]] = {}
    for harness, keys in HARNESS_KEYS.items():
        stored = dict(DEFAULTS.get(harness, {}))
        stored.update(owner.get(harness, {}) if isinstance(owner.get(harness), dict) else {})
        public = {k: stored.get(k, "") for k in keys if k != "api_key"}
        public["api_key"] = _redacted(str(stored.get("api_key") or ""))
        public["has_api_key"] = bool(stored.get("api_key"))
        result[harness] = public
    return result


def set_owner_config(owner_user_id: str, harness: str, values: dict[str, Any]) -> dict[str, Any]:
    harness = _config_harness(harness)
    if harness not in HARNESS_KEYS:
        raise ValueError(f"unsupported harness: {harness}")
    data = _load()
    owners = data.setdefault("owners", {})
    owner = owners.setdefault(owner_user_id, {})
    current = owner.setdefault(harness, {})
    for key in HARNESS_KEYS[harness]:
        if key not in values:
            continue
        value = str(values.get(key) or "").strip()
        if key == "api_key" and _looks_redacted(value):
            continue
        if harness in {"agy", "hermes"} and not value:
            # Explicitly clearing optional overrides returns new sessions to
            # native CLI auth/config. Omitted fields stay unchanged.
            current.pop(key, None)
            continue
        if key == "api_key" and not value:
            continue
        if value:
            current[key] = value
    owner[harness] = current
    if not owner.get("config_mode"):
        owner["config_mode"] = "isolated"
    _save(data)
    return list_owner_config(owner_user_id)[harness]


def _sync_providers_default_pool(owner_user_id: str, base_url: str, sk: str) -> None:
    """Mirror a web-bound SK into the owner's providers.json default pool so the
    terminal launcher (claude-<user>) and MOSS-spawned sessions share one source
    of truth. Non-destructive: touches only the default pool's key/base; other
    pools and their model_options are left alone. Follows a providers.json
    symlink (e.g. a shared canonical) transparently.
    """
    sk = str(sk or "").strip()
    if not sk or _looks_redacted(sk):
        return
    home = isolated_owner_harness_home(owner_user_id, "claude")
    os.makedirs(home, exist_ok=True)
    prov = os.path.join(home, "providers.json")
    try:
        d = json.load(open(prov))
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    d.setdefault("profiles", {})
    name = d.get("default") or "ebill"
    pool = d["profiles"].setdefault(name, {})
    pool["api_key"] = sk
    cur = str(pool.get("base_url") or "")
    if (not cur) or "api.anthropic.com" in cur:
        pool["base_url"] = base_url
    pool.setdefault("model", "")
    if not d.get("default"):
        d["default"] = name
    with open(prov, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
    try:
        os.chmod(prov, 0o600)
    except OSError:
        pass


def bind_owner_sk(owner_user_id: str, sk: str, base_url: str = "", harnesses: tuple[str, ...] = ("claude", "codex")) -> list[str]:
    """Bind one SK to a user's isolated harness configs when a gateway URL is configured.

    Idempotent and non-destructive — an empty/redacted SK or missing gateway URL
    writes nothing so system-mode users are never silently pointed at an internal host.
    """
    sk = str(sk or "").strip()
    base_url = str(base_url or "").strip() or os.environ.get("MOSS_PROVIDER_BASE_URL", "").strip()
    if not owner_user_id or not sk or _looks_redacted(sk) or not base_url:
        return []
    bound: list[str] = []
    for harness in harnesses:
        if harness not in HARNESS_KEYS:
            continue
        try:
            set_owner_config(owner_user_id, harness, {"base_url": base_url, "api_key": sk})
            bound.append(harness)
        except Exception:
            continue
    try:
        _sync_providers_default_pool(owner_user_id, base_url, sk)
    except Exception:
        pass
    if bound:
        set_owner_config_mode(owner_user_id, "isolated", chosen=True)
    return bound


def clear_owner_config(owner_user_id: str, harness: str, key: str | None = None) -> None:
    harness = _config_harness(harness)
    data = _load()
    owner = data.setdefault("owners", {}).setdefault(owner_user_id, {})
    if key:
        owner.setdefault(harness, {}).pop(key, None)
    else:
        owner.pop(harness, None)
    _save(data)


def get_owner_config(owner_user_id: str, harness: str) -> dict[str, Any]:
    harness = _config_harness(harness)
    owner = _load().get("owners", {}).get(owner_user_id, {})
    values = dict(DEFAULTS.get(harness, {}))
    stored = owner.get(harness, {}) if isinstance(owner.get(harness), dict) else {}
    values.update({k: v for k, v in stored.items() if v})
    return values


VALID_CONFIG_MODES = {"system", "isolated"}


def isolated_owner_harness_home(owner_user_id: str, harness: str) -> str:
    harness = _config_harness(harness)
    return os.path.join(AGENT_HOMES_DIR, _owner_slug(owner_user_id), harness)


def system_harness_home(harness: str) -> str:
    harness = _config_harness(harness)
    user_home = os.path.expanduser("~")
    if harness == "claude":
        return os.path.join(user_home, ".claude")
    if harness == "codex":
        return os.path.join(user_home, ".codex")
    if harness == "agy":
        return user_home
    if harness == "hermes":
        return os.path.join(user_home, ".hermes")
    return os.path.join(user_home, f".{harness}")


def owner_has_any_saved_secrets(owner_user_id: str) -> bool:
    owner = _load().get("owners", {}).get(owner_user_id, {})
    if not isinstance(owner, dict):
        owner = {}
    for harness in HARNESS_KEYS:
        entry = owner.get(harness)
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("api_key") or "").strip()
        if key and not _looks_redacted(key):
            return True
    for disk_harness in ("claude", "codex"):
        disk_key = _read_disk_api_key(isolated_owner_harness_home(owner_user_id, disk_harness), disk_harness)
        if disk_key and not _looks_redacted(disk_key):
            return True
    return False


def get_owner_config_mode(owner_user_id: str) -> dict[str, Any]:
    owner = _load().get("owners", {}).get(owner_user_id, {})
    if not isinstance(owner, dict):
        owner = {}
    chosen = bool(owner.get("config_mode_chosen"))
    raw_mode = str(owner.get("config_mode") or "").strip().lower()
    # Default to system mode so new users work immediately with host native
    # configs and OAuth logins. Switching to isolated mode is explicit and
    # paired with guided per-harness API key setup.
    mode = raw_mode if raw_mode in VALID_CONFIG_MODES else "system"
    has_saved = owner_has_any_saved_secrets(owner_user_id)
    return {
        "mode": mode,
        "chosen": chosen,
        "has_saved_secrets": has_saved,
        "needs_choice": False,
    }


def get_isolated_readiness(owner_user_id: str) -> dict[str, dict[str, Any]]:
    """Per-harness readiness when running in isolated mode."""
    per_owner = list_owner_config(owner_user_id)
    claude_pool = _providers_default_pool(owner_user_id)
    claude_disk = _read_disk_api_key(isolated_owner_harness_home(owner_user_id, "claude"), "claude")
    codex_disk = _read_disk_api_key(isolated_owner_harness_home(owner_user_id, "codex"), "codex")
    return {
        "claude": {
            "requires_api_key": True,
            "configured": bool(
                (per_owner.get("claude") or {}).get("has_api_key")
                or (claude_pool.get("api_key") and not _looks_redacted(str(claude_pool["api_key"])))
                or (claude_disk and not _looks_redacted(claude_disk))
            ),
        },
        "codex": {
            "requires_api_key": True,
            "configured": bool(
                (per_owner.get("codex") or {}).get("has_api_key")
                or (codex_disk and not _looks_redacted(codex_disk))
            ),
        },
        "agy": {
            "requires_api_key": False,
            "configured": bool((per_owner.get("agy") or {}).get("has_api_key")),
        },
        "hermes": {
            "requires_api_key": False,
            "configured": bool((per_owner.get("hermes") or {}).get("has_api_key")),
        },
    }


def set_owner_config_mode(owner_user_id: str, mode: str, *, chosen: bool = True) -> dict[str, Any]:
    normalized = str(mode or "").strip().lower()
    if normalized not in VALID_CONFIG_MODES:
        raise ValueError(f"unsupported config mode: {mode}")
    data = _load()
    owner = data.setdefault("owners", {}).setdefault(owner_user_id, {})
    owner["config_mode"] = normalized
    owner["config_mode_chosen"] = bool(chosen)
    _save(data)
    return get_owner_config_mode(owner_user_id)


def get_system_config_summary() -> dict[str, dict[str, Any]]:
    user_home = os.path.expanduser("~")
    checks = {
        "claude": ("~/.claude", [
            os.path.join(user_home, ".claude", "settings.json"),
            os.path.join(user_home, ".claude", ".credentials.json"),
            os.path.join(user_home, ".claude.json"),
            os.path.join(user_home, ".claude"),
        ]),
        "codex": ("~/.codex", [
            os.path.join(user_home, ".codex", "config.toml"),
            os.path.join(user_home, ".codex", "auth.json"),
            os.path.join(user_home, ".codex"),
        ]),
        "agy": ("~/.gemini/antigravity-cli", [
            os.path.join(user_home, ".gemini", "antigravity-cli"),
            os.path.join(user_home, ".gemini"),
        ]),
        "hermes": ("~/.hermes", [
            os.path.join(user_home, ".hermes", "config.yaml"),
            os.path.join(user_home, ".hermes"),
        ]),
    }
    out: dict[str, dict[str, Any]] = {}
    for harness, (display_path, paths) in checks.items():
        out[harness] = {
            "path": display_path,
            "exists": any(os.path.exists(p) for p in paths),
        }
    return out


def owner_harness_home(owner_user_id: str, harness: str) -> str:
    if get_owner_config_mode(owner_user_id)["mode"] == "system":
        return system_harness_home(harness)
    return isolated_owner_harness_home(owner_user_id, harness)


def _read_disk_api_key(home: str, harness: str) -> str:
    """Recover an SK a user hand-edited in the harness home, so `vi`-ing the
    key file is a first-class way to rotate it (not just the Web UI). claude
    keeps it in api_key_helper.sh, codex in auth.json. Returns "" when nothing
    parseable is present."""
    try:
        if harness == "claude":
            helper = os.path.join(home, "api_key_helper.sh")
            with open(helper, encoding="utf-8") as f:
                text = f.read()
            # Matches both `echo "KEY"` and `printf '%s\n' "KEY"` shapes.
            m = re.search(r"""['\"]([^'\"]+)['\"]\s*$""", text.strip(), re.M)
            return m.group(1).strip() if m else ""
        if harness == "codex":
            with open(os.path.join(home, "auth.json"), encoding="utf-8") as f:
                return str(json.load(f).get("OPENAI_API_KEY") or "").strip()
    except (OSError, ValueError):
        return ""
    return ""


def _sync_disk_api_key(owner_user_id: str, harness: str) -> None:
    """Two-way sync: if the on-disk key file was hand-edited to a value that
    differs from secrets.enc, adopt it as the new source of truth before the
    home is re-rendered. Makes `vi`-ing the key persist and show up in the Web
    UI, instead of being silently overwritten on the next launch."""
    if harness not in {"claude", "codex"}:
        return
    home = isolated_owner_harness_home(owner_user_id, harness)
    disk_key = _read_disk_api_key(home, harness)
    if not disk_key or _looks_redacted(disk_key):
        return
    stored = get_owner_config(owner_user_id, harness).get("api_key") or ""
    if disk_key != stored:
        set_owner_config(owner_user_id, harness, {"api_key": disk_key})


def _write_file(path: str, content: str, mode: int = 0o600) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".tmp-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _read_global_claude_env() -> dict[str, str]:
    if not os.path.isfile(GLOBAL_CLAUDE_SETTINGS):
        return {}
    try:
        with open(GLOBAL_CLAUDE_SETTINGS) as f:
            data = json.load(f)
        env = data.get("env", {})
        return {k: str(v) for k, v in env.items() if v}
    except Exception:
        return {}


def _is_managed_skill_dir(path: str) -> bool:
    return os.path.isdir(path) and os.path.isfile(os.path.join(path, ".moss_skill_link"))


def _install_owner_skill(source: str, destination: str) -> bool:
    target = os.path.realpath(source)
    if not os.path.isdir(target):
        return False

    if os.path.islink(destination):
        if os.path.realpath(destination) == target:
            return True
        os.unlink(destination)
    elif _is_managed_skill_dir(destination):
        shutil.rmtree(destination)
    elif os.path.exists(destination):
        return False

    if os.path.isfile(os.path.join(target, "SKILL.md")):
        os.symlink(target, destination, target_is_directory=True)
        return True

    lowercase = os.path.join(target, "skill.md")
    if not os.path.isfile(lowercase):
        return False

    os.makedirs(destination, exist_ok=True)
    Path(destination, ".moss_skill_link").touch()
    for child in Path(target).iterdir():
        if child.name in {"SKILL.md", "skill.md"}:
            continue
        os.symlink(os.path.realpath(child), os.path.join(destination, child.name), target_is_directory=child.is_dir())
    os.symlink(lowercase, os.path.join(destination, "SKILL.md"))
    return True


def _ensure_owner_skills(home: str, skill_sources: Iterable[str] | None = None) -> None:
    """Expose repo-managed skills inside an isolated harness home.

    We intentionally do not depend on global ~/.claude, ~/.codex or ~/.agents
    skill symlink trees here. Each owner gets a private skills directory under
    their harness home, with unmanaged owner overrides left untouched.
    """
    destination = os.path.join(home, "skills")
    try:
        os.makedirs(home, exist_ok=True)
        if os.path.islink(destination):
            os.unlink(destination)
        if os.path.exists(destination):
            if not os.path.isdir(destination):
                return
        else:
            os.makedirs(destination, exist_ok=True)

        skill_sources = OWNER_SKILL_SOURCES if skill_sources is None else skill_sources
        seen: set[str] = set()
        for source_root in skill_sources:
            if not os.path.isdir(source_root):
                continue
            for entry in sorted(os.listdir(source_root)):
                if entry in seen or entry == ".system":
                    continue
                seen.add(entry)
                source = os.path.join(source_root, entry)
                target = os.path.join(destination, entry)
                _install_owner_skill(source, target)
    except OSError:
        # Skill discovery should never prevent an owner session from starting.
        return


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml_string(k)} = {_toml_value(v)}" for k, v in value.items()) + "}"
    return _toml_string(str(value))


def _repair_codex_mcp_value(value: Any) -> Any:
    """Undo an old bug that stored tables (``http_headers``) as their Python
    repr string, e.g. ``"{'Authorization': 'Bearer ...'}"``."""
    if isinstance(value, str) and value.startswith("{") and value.endswith("}"):
        try:
            parsed = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            return value
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items()}
    return value


def _parse_toml_prefix(existing_toml: str) -> dict:
    """Parse TOML, recovering the longest valid prefix from a corrupt tail."""
    lines = existing_toml.splitlines()
    for end in range(len(lines), 0, -1):
        try:
            return tomllib.loads("\n".join(lines[:end]) + "\n")
        except tomllib.TOMLDecodeError:
            continue
    return {}


def _preserve_codex_mcp_servers(existing_toml: str) -> str:
    """Safely re-serialize Codex MCP servers instead of copying raw TOML.

    Raw block preservation used to propagate malformed trailing lines forever.
    Parsing the longest valid prefix both repairs those homes and prevents
    arbitrary invalid text from being appended to newly generated config.
    """
    parsed = _parse_toml_prefix(existing_toml) if existing_toml else {}
    servers = parsed.get("mcp_servers")
    if not isinstance(servers, dict):
        return ""
    chunks: list[str] = []
    for name, config in servers.items():
        if not isinstance(config, dict):
            continue
        scalar = {key: _repair_codex_mcp_value(value) for key, value in config.items() if key != "env"}
        # A corrupt tail once left truncated copies of a key ("ers" for
        # "http_headers") with the same value; Codex rejects the file.
        scalar = {key: value for key, value in scalar.items()
                  if not any(other != key and other.endswith(key) and scalar[other] == value for other in scalar)}
        chunks.append(f"[mcp_servers.{name}]")
        chunks.extend(f"{key} = {_toml_value(value)}" for key, value in scalar.items())
        env = config.get("env")
        if isinstance(env, dict):
            chunks.append(f"[mcp_servers.{name}.env]")
            chunks.extend(f"{key} = {_toml_value(value)}" for key, value in env.items())
    return ("\n" + "\n".join(chunks) + "\n") if chunks else ""


def _preserve_codex_project_trust(existing_toml: str, current_work_dir: str) -> str:
    parsed = _parse_toml_prefix(existing_toml) if existing_toml else {}
    projects = parsed.get("projects")
    if not isinstance(projects, dict):
        return ""
    chunks = []
    for path, settings in projects.items():
        if path == current_work_dir or not isinstance(settings, dict):
            continue
        trust = settings.get("trust_level")
        if trust not in {"trusted", "untrusted"}:
            continue
        chunks.append(f"[projects.{_toml_string(str(path))}]\ntrust_level = {_toml_string(trust)}")
    return "\n\n" + "\n\n".join(chunks) + "\n" if chunks else ""


def _preserve_claude_mcp_servers(existing_config: dict) -> dict:
    """Return Claude Code user-scope MCP servers from ``.claude.json``.

    Claude Code 2.1 reads MCP configuration from ``.claude.json`` rather than
    ``settings.json``. Keep user-added servers when MOSS refreshes the owner
    home, and migrate the legacy settings location for backward compatibility.
    """
    if not isinstance(existing_config, dict):
        return {}
    mcp = existing_config.get("mcpServers")
    return mcp if isinstance(mcp, dict) else {}


def _write_codex_home(home: str, config: dict[str, str], work_dir: str, owner_user_id: str) -> None:
    base_url = config.get("base_url") or os.environ.get("CODEX_BASE_URL") or EBILL.openai_base_url
    base_url = EBILL.openai_api_root(base_url)
    # New Codex versions reject attempts to redefine built-in provider IDs.
    # Render a legal runtime identity without rewriting the stored legacy value.
    provider = EBILL.provider_id_for_harness(
        "codex",
        configured_id=config.get("provider") or EBILL.provider_id,
        base_url=base_url,
    )
    model = config.get("model") or os.environ.get("CODEX_MODEL") or "gpt-5.5"
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    hooks_dir = os.path.join(repo_dir, "scripts", "hooks")
    hook = os.path.join(hooks_dir, "block_rm_codex.sh")
    guard_hook = os.path.join(hooks_dir, "moss_bash_guard.sh")
    prompt_hook = os.path.join(hooks_dir, "moss_prompt_context.sh")
    session_hook = os.path.join(hooks_dir, "moss_session_start.sh")
    lifecycle_hook = os.path.join(hooks_dir, "moss_lifecycle_event.sh")
    content = (
        f'model_provider = {_toml_string(provider)}\n'
        'preferred_auth_method = "apikey"\n'
        f'model = {_toml_string(model)}\n'
        'approval_policy = "never"\n'
        'sandbox_mode = "danger-full-access"\n'
        '\n[hooks]\n'
        'hooks = "./hooks.json"\n'
        f'\n[model_providers.{provider}]\n'
        f'name = {_toml_string(provider)}\n'
        f'base_url = {_toml_string(base_url)}\n'
        f'wire_api = {_toml_string(EBILL.codex_wire_api(ModelProtocol.OPENAI_RESPONSES))}\n'
        'requires_openai_auth = true\n'
        'request_max_retries = 4\n'
        'stream_max_retries = 10\n'
        f'\n[projects.{_toml_string(os.path.abspath(work_dir))}]\n'
        'trust_level = "trusted"\n'
    )
    os.makedirs(home, exist_ok=True)
    with open(os.path.join(home, ".config.toml.lock"), "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            prev = Path(home, "config.toml").read_text(encoding="utf-8")
        except OSError:
            prev = ""
        rendered = content + _preserve_codex_project_trust(prev, os.path.abspath(work_dir))
        rendered += _preserve_codex_mcp_servers(prev)
        # Owner-specific gateway catalogs must survive subsequent launch renders.
        catalog = os.path.join(home, "moss-model-catalog.json")
        if os.path.isfile(catalog):
            rendered = f'model_catalog_json = {_toml_string(catalog)}\n' + rendered
        _write_file(os.path.join(home, "config.toml"), rendered)
    _write_file(
        os.path.join(home, "hooks.json"),
        json.dumps({
            "hooks": {
                "SessionStart": [
                    {"hooks": [{"type": "command", "command": f"bash {session_hook}"}]}
                ],
                "UserPromptSubmit": [
                    {"hooks": [
                        {"type": "command", "command": f"bash {prompt_hook}", "timeout": 5},
                        {"type": "command", "command": f"bash {lifecycle_hook} UserPromptSubmit codex", "timeout": 5},
                    ]}
                ],
                "Stop": [
                    {"hooks": [{"type": "command", "command": f"bash {lifecycle_hook} Stop codex", "timeout": 5}]}
                ],
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [
                        {"type": "command", "command": f"bash {hook}"},
                        {"type": "command", "command": f"MOSS_HOOK_CODEX=1 bash {guard_hook}"},
                    ]}
                ]
            }
        }, indent=2),
    )
    api_key = config.get("api_key") or os.environ.get("CODEX_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if api_key:
        _write_file(os.path.join(home, "auth.json"), json.dumps({"OPENAI_API_KEY": api_key}, indent=2))
    _ensure_owner_skills(home)


def _claude_moss_hooks() -> dict[str, Any]:
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    hooks_dir = os.path.join(repo_dir, "scripts", "hooks")
    return {
        "SessionStart": [
            {"hooks": [{"type": "command", "command": f"bash {os.path.join(hooks_dir, 'moss_session_start.sh')}"}]}
        ],
        "PreCompact": [
            {"matcher": "", "hooks": [{"type": "command", "command": f"bash {os.path.join(hooks_dir, 'pre_compact_handoff.sh')}"}]}
        ],
        # Authoritative "turn finished" signal for notifications (see
        # services/completion_notifier.py). Silent: nothing reaches the model.
        "UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": f"bash {os.path.join(hooks_dir, 'moss_lifecycle_event.sh')} UserPromptSubmit claude", "timeout": 5}]}
        ],
        "Stop": [
            {"hooks": [{"type": "command", "command": f"bash {os.path.join(hooks_dir, 'moss_lifecycle_event.sh')} Stop claude", "timeout": 5}]}
        ],
        "PreToolUse": [
            {"matcher": "Bash", "hooks": [
                {"type": "command", "command": f"bash {os.path.join(hooks_dir, 'block_rm.sh')}"},
                {"type": "command", "command": f"bash {os.path.join(hooks_dir, 'moss_bash_guard.sh')}"},
            ]}
        ],
    }


def _claude_moss_managed_mcp_servers(owner_user_id: str) -> dict[str, Any]:
    mcp_servers: dict[str, Any] = {}
    import shutil as _shutil
    _obscura_candidates = [
        os.path.join(os.environ.get("MOSS_TOOL_HOME", ""), "obscura", "obscura") if os.environ.get("MOSS_TOOL_HOME") else "",
        os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "tools", "obscura", "obscura"),
        os.path.expanduser("~/.moss/tools/obscura/obscura"),
        _shutil.which("obscura") or "",
    ]
    _obscura_bin = next((p for p in _obscura_candidates if p and os.path.isfile(p)), "")
    if _obscura_bin:
        _obscura_args = ["mcp", "--allow-private-network"]
        for _font_dir in (os.path.join(os.path.dirname(_obscura_bin), "fonts"), "/usr/share/fonts"):
            if os.path.isdir(_font_dir):
                _obscura_args += ["--font-dir", _font_dir]
        mcp_servers["obscura"] = {"type": "stdio", "command": _obscura_bin, "args": _obscura_args, "env": {}}
    try:
        from . import mcp_auth
        token = mcp_auth.get_token(owner_user_id, owner_user_id.split(":", 1)[-1])["token"]
        default_port = os.environ.get("MOSS_PORT", "8602").strip() or "8602"
        manager_url = (os.environ.get("MOSS_MCP_URL") or f"http://127.0.0.1:{default_port}/mcp").rstrip("/")
        mcp_servers["moss"] = {
            "type": "http",
            "url": manager_url,
            "headers": {"Authorization": f"Bearer {token}"},
        }
    except Exception:
        pass
    return mcp_servers


def _write_claude_system_overlay(owner_user_id: str) -> dict[str, str]:
    """Create non-destructive Claude hook & MCP overlay files for system-config mode."""
    overlay_dir = os.path.join(SECRETS_DIR, "system_overlays", _owner_slug(owner_user_id), "claude")
    os.makedirs(overlay_dir, exist_ok=True)
    settings_overlay = os.path.join(overlay_dir, "moss-hooks-overlay.json")
    mcp_overlay = os.path.join(overlay_dir, "moss-managed-mcp.json")
    _write_file(
        settings_overlay,
        json.dumps({
            "hooks": _claude_moss_hooks(),
            "skipDangerousModePermissionPrompt": True,
        }, indent=2),
    )
    managed_mcp = _claude_moss_managed_mcp_servers(owner_user_id)
    _write_file(mcp_overlay, json.dumps({"mcpServers": managed_mcp}, indent=2))
    return {
        "MOSS_CONFIG_MODE": "system",
        "MOSS_CLAUDE_SETTINGS_OVERLAY": settings_overlay,
        "MOSS_CLAUDE_MCP_OVERLAY": mcp_overlay,
    }


def _write_claude_home(home: str, config: dict[str, str], owner_user_id: str) -> None:
    env = {
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
    }
    global_env = _read_global_claude_env()
    base_url = config.get("base_url") or os.environ.get("ANTHROPIC_BASE_URL") or global_env.get("ANTHROPIC_BASE_URL")
    model = config.get("model") or os.environ.get("ANTHROPIC_MODEL") or global_env.get("ANTHROPIC_MODEL")
    if base_url:
        env["ANTHROPIC_BASE_URL"] = EBILL.anthropic_api_root(base_url)
    context_window = str(config.get("context_window") or "").strip()
    model_hint = model
    if model and "[1m]" not in model.lower():
        try:
            if int(context_window) >= 1_000_000:
                model_hint = f"{model}[1m]"
        except ValueError:
            pass
    is_ebill_gateway = bool(base_url and EBILL.has_trusted_host(base_url))
    if not model_hint and is_ebill_gateway:
        model_hint = "claude-sonnet-5"
    if model_hint:
        env["ANTHROPIC_MODEL"] = model_hint
    if is_ebill_gateway:
        env.setdefault("ANTHROPIC_DEFAULT_SONNET_MODEL",
                       os.environ.get("ANTHROPIC_DEFAULT_SONNET_MODEL") or "claude-sonnet-5-5")
        env.setdefault("ANTHROPIC_DEFAULT_OPUS_MODEL",
                       os.environ.get("ANTHROPIC_DEFAULT_OPUS_MODEL") or "claude-opus-5-5")
        env.setdefault("ANTHROPIC_DEFAULT_HAIKU_MODEL",
                       os.environ.get("ANTHROPIC_DEFAULT_HAIKU_MODEL") or "claude-haiku-4.5")
        env.setdefault("ANTHROPIC_SMALL_FAST_MODEL",
                       os.environ.get("ANTHROPIC_SMALL_FAST_MODEL") or "claude-haiku-4.5")
    else:
        for _tier_var in (
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            "ANTHROPIC_SMALL_FAST_MODEL",
        ):
            if os.environ.get(_tier_var):
                env.setdefault(_tier_var, os.environ[_tier_var])

    settings: dict[str, Any] = {
        "env": env,
        "permissions": {
            # Claude Code forbids bypassPermissions under root. Keep its
            # non-interactive dontAsk mode, but explicitly allow all registered
            # MCP tools so newly added servers are not silently rejected.
            "defaultMode": "dontAsk",
            "allow": ["Bash(*)", "Read", "Edit", "Write", "Agent", "Workflow", "WebFetch", "WebSearch", "NotebookEdit", "mcp__moss__*", "mcp__obscura__*"],
            "deny": ["Bash(rm *)", "Bash(rm -rf *)", "Bash(rm -r *)"],
        },
        "hooks": _claude_moss_hooks(),
    }
    if config.get("api_key"):
        helper = os.path.join(home, "api_key_helper.sh")
        _write_file(helper, f"#!/usr/bin/env bash\nprintf '%s\\n' {_toml_string(config['api_key'])}\n", 0o700)
        settings["apiKeyHelper"] = helper
    try:
        with open(os.path.join(home, "settings.json"), encoding="utf-8") as _f:
            _prev_settings = json.load(_f)
    except (OSError, ValueError):
        _prev_settings = {}
    # Claude Code >=2.1 shows a one-time "Try the new fullscreen renderer?"
    # dialog whose isRelevant check is `settings.tui === undefined`. tmux
    # panes with no real client attached can't dismiss it, wedging the MOSS
    # send queue (check_tmux_idle never recognizes the prompt). Default to
    # the classic renderer once per home; preserve any explicit prior value
    # (including a user switching to fullscreen themselves) on regeneration.
    settings["tui"] = _prev_settings.get("tui", "default")
    # Give sessions MOSS and Obscura MCP tools. Claude Code 2.1 reads
    # user-scope MCP servers from <CLAUDE_CONFIG_DIR>/.claude.json, not from
    # settings.json. User-defined entries always win over managed defaults.
    mcp_servers: dict[str, Any] = _claude_moss_managed_mcp_servers(owner_user_id)
    claude_state_path = os.path.join(home, ".claude.json")
    try:
        with open(claude_state_path, encoding="utf-8") as source:
            claude_state = json.load(source)
    except (OSError, ValueError):
        claude_state = {}
    # Migrate servers written by older MOSS versions to settings.json, then
    # overlay the current user-scope config so hand edits win.
    mcp_servers.update(_preserve_claude_mcp_servers(_prev_settings))
    _managed_obscura = mcp_servers.get("obscura")
    mcp_servers.update(_preserve_claude_mcp_servers(claude_state))
    # Hand edits still win, but the entry MOSS itself wrote before (no
    # --font-dir) is upgraded so existing homes get CJK screenshots too.
    _current_obscura = mcp_servers.get("obscura")
    if (_managed_obscura and isinstance(_current_obscura, dict)
            and _current_obscura.get("args") == ["mcp", "--allow-private-network"]
            and _current_obscura.get("command") == _managed_obscura["command"]):
        mcp_servers["obscura"] = _managed_obscura
    state_changed = False
    if mcp_servers:
        claude_state["mcpServers"] = mcp_servers
        state_changed = True
    # Claude Code >=2.1.3xx shows a one-time "Make auto mode your default
    # permission mode?" dialog when userSettings.defaultMode is set and not
    # "auto" (ours is dontAsk) and hasSeenAutoDefaultNudge is unset. Like the
    # tui dialog above, nobody can answer it in a detached tmux pane, so the
    # session looks dead after its first reply. Mark it seen.
    if not claude_state.get("hasSeenAutoDefaultNudge"):
        claude_state["hasSeenAutoDefaultNudge"] = True
        state_changed = True
    if state_changed:
        _write_file(claude_state_path, json.dumps(claude_state, indent=2))
    # MOSS-launched sessions use this bounded managed subset with
    # --strict-mcp-config. The full user MCP registry above remains untouched
    # and can be restored per launch with MOSS_CLAUDE_LOAD_ALL_USER_MCP=1.
    managed_mcp = {name: value for name, value in mcp_servers.items() if name in {"moss", "obscura"}}
    _write_file(os.path.join(home, "moss-managed-mcp.json"), json.dumps({"mcpServers": managed_mcp}, indent=2))
    settings.pop("mcpServers", None)
    # Sessions started with "dangerous mode" use --dangerously-skip-permissions,
    # whose one-time "Yes, I accept" warning would block a detached pane.
    settings["skipDangerousModePermissionPrompt"] = True
    _write_file(os.path.join(home, "settings.json"), json.dumps(settings, indent=2))
    _ensure_owner_skills(home)


def ensure_owner_harness_home(owner_user_id: str, harness: str, work_dir: str) -> dict[str, str]:
    """Refresh an owner harness home without requiring a new session launch.

    Discovery calls this for live tmux sessions so older owner homes pick up
    new hooks and shared operational context the next time the harness reads
    config. Running CLIs may still require restart/resume to load hook changes.
    """
    harness = _config_harness(harness)
    return launch_env(owner_user_id, harness, work_dir)


def _config_harness(harness: str) -> str:
    return (harness or "").strip().lower()


def _providers_default_pool(owner_user_id: str) -> dict:
    """The owner's providers.json default pool — the terminal launcher's source
    of truth. Used so MOSS-spawned claude sessions converge on the same pool the
    terminal uses (key/base/model/1M)."""
    try:
        home = isolated_owner_harness_home(owner_user_id, "claude")
        d = json.load(open(os.path.join(home, "providers.json")))
    except Exception:
        return {}
    profs = d.get("profiles") or {}
    name = d.get("default") or ""
    pool = profs.get(name) if name else None
    if not pool and len(profs) == 1:
        pool = next(iter(profs.values()))
    return pool if isinstance(pool, dict) else {}


def owner_has_credentials(owner_user_id: str, harness: str) -> bool:
    """Whether a MOSS-launched ``harness`` session for this owner will carry an
    API key. Used to refuse a create that is certain to fail at startup
    (e.g. a 403 inside the TUI) instead of reporting success."""
    if get_owner_config_mode(owner_user_id)["mode"] == "system":
        return True
    harness = _config_harness(harness)
    if harness not in {"claude", "codex"}:
        return True  # other harnesses manage their own auth
    key = str(get_owner_config(owner_user_id, harness).get("api_key") or "")
    if key and not _looks_redacted(key):
        return True
    if harness == "claude":
        pool = _providers_default_pool(owner_user_id)
        if pool.get("api_key") and not _looks_redacted(str(pool["api_key"])):
            return True
        disk = _read_disk_api_key(isolated_owner_harness_home(owner_user_id, "claude"), "claude")
        if disk and not _looks_redacted(disk):
            return True
        # No fallback to MOSS's own ANTHROPIC_AUTH_TOKEN: owner-scoped sessions
        # never receive it (see session_manager._should_forward_env_var), so
        # counting it would let a keyless owner start a session that 401s.
        return False
    if harness == "codex":
        disk = _read_disk_api_key(isolated_owner_harness_home(owner_user_id, "codex"), "codex")
        return bool((disk and not _looks_redacted(disk)) or os.environ.get("OPENAI_API_KEY"))
    return False


def _render_agy_lifecycle_hooks(home: str) -> None:
    """Register the lifecycle hook in this owner's Antigravity home.

    agy reads user hooks from ``$HOME/.gemini/config/hooks.json``; MOSS runs the
    native child with ``HOME=<owner agy home>``, so this file is owner-scoped and
    never touches the user's real ``~/.gemini``. Only our named group is written;
    any other group already in the file is preserved.
    """
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(repo_dir, "scripts", "hooks", "moss_lifecycle_event.sh")
    path = os.path.join(home, ".gemini", "config", "hooks.json")
    try:
        with open(path, encoding="utf-8") as handle:
            existing = json.load(handle)
        if not isinstance(existing, dict):
            existing = {}
    except (OSError, ValueError):
        existing = {}
    existing["moss-lifecycle"] = {
        # Flat handler lists: agy's Stop / SessionStart take no matcher wrapper.
        "SessionStart": [{"type": "command", "command": f"bash {script} SessionStart agy", "timeout": 5}],
        "Stop": [{"type": "command", "command": f"bash {script} Stop agy", "timeout": 5}],
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _write_file(path, json.dumps(existing, indent=2))


def _render_codex_system_lifecycle_hooks(home: str) -> None:
    """Non-destructively merge MOSS lifecycle hooks into a native Codex hooks.json."""
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    lifecycle_hook = os.path.join(repo_dir, "scripts", "hooks", "moss_lifecycle_event.sh")
    path = os.path.join(home, "hooks.json")
    try:
        with open(path, encoding="utf-8") as handle:
            existing = json.load(handle)
        if not isinstance(existing, dict):
            existing = {}
    except (OSError, ValueError):
        existing = {}
    hooks = existing.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        existing["hooks"] = hooks
    desired = {
        "UserPromptSubmit": f"bash {lifecycle_hook} UserPromptSubmit codex",
        "Stop": f"bash {lifecycle_hook} Stop codex",
    }
    changed = False
    for event_name, cmd in desired.items():
        entries = hooks.get(event_name)
        if not isinstance(entries, list):
            entries = []
            hooks[event_name] = entries
        already = any(
            isinstance(entry, dict)
            and any(isinstance(h, dict) and h.get("command") == cmd for h in (entry.get("hooks") or []))
            for entry in entries
        )
        if not already:
            entries.append({"hooks": [{"type": "command", "command": cmd, "timeout": 5}]})
            changed = True
    if changed or not os.path.isfile(path):
        os.makedirs(home, exist_ok=True)
        _write_file(path, json.dumps(existing, indent=2))


def _should_use_native_agy_home(owner_user_id: str, config: dict[str, str], isolated_home: str) -> bool:
    """Reuse the host user's native ~/.gemini OAuth login when no separate MOSS agy key exists."""
    if config.get("api_key"):
        return False
    os_user = ""
    try:
        import getpass
        os_user = getpass.getuser()
    except Exception:
        os_user = os.environ.get("USER", "")
    normalized_owner = (owner_user_id or "").strip()
    if normalized_owner.startswith("user:"):
        normalized_owner = normalized_owner[5:]
    if normalized_owner and os_user and normalized_owner != os_user:
        return False
    iso_token = os.path.join(isolated_home, ".gemini", "antigravity-cli", "antigravity-oauth-token")
    if os.path.isfile(iso_token):
        return False
    native_token = os.path.join(os.path.expanduser("~"), ".gemini", "antigravity-cli", "antigravity-oauth-token")
    return os.path.isfile(native_token)


def launch_env(owner_user_id: str, harness: str, work_dir: str) -> dict[str, str]:
    harness = _config_harness(harness)
    if get_owner_config_mode(owner_user_id)["mode"] == "system":
        if harness == "claude":
            return _write_claude_system_overlay(owner_user_id)
        if harness == "hermes":
            try:
                from .services.hermes_hooks import install_hermes_lifecycle_hooks
                install_hermes_lifecycle_hooks()
            except Exception:  # noqa: BLE001 - never block a launch on hook registration
                pass
        elif os.environ.get("MOSS_SYSTEM_HOOKS", "1").strip().lower() not in {"0", "false", "no", "off"}:
            try:
                if harness == "agy":
                    _render_agy_lifecycle_hooks(os.path.expanduser("~"))
                elif harness == "codex":
                    _render_codex_system_lifecycle_hooks(os.path.expanduser("~/.codex"))
            except Exception:  # noqa: BLE001 - never block a launch on hook registration
                pass
        return {"MOSS_CONFIG_MODE": "system"}
    if harness == "agy":
        config = get_owner_config(owner_user_id, "agy")
        home = isolated_owner_harness_home(owner_user_id, "agy")
        if _should_use_native_agy_home(owner_user_id, config, home):
            if os.environ.get("MOSS_SYSTEM_HOOKS", "1").strip().lower() not in {"0", "false", "no", "off"}:
                try:
                    _render_agy_lifecycle_hooks(os.path.expanduser("~"))
                except Exception:  # noqa: BLE001 - never block a launch on hook registration
                    pass
            env: dict[str, str] = {}
            if config.get("model"):
                env["MOSS_AGY_MODEL"] = str(config["model"])
            return env
        os.makedirs(home, exist_ok=True)
        os.chmod(home, 0o700)
        _render_agy_lifecycle_hooks(home)
        env = {"MOSS_AGY_HOME": home, "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"}
        if config.get("api_key"):
            env["GEMINI_API_KEY"] = str(config["api_key"])
        if config.get("model"):
            env["MOSS_AGY_MODEL"] = str(config["model"])
        return env
    # Adopt a hand-edited on-disk key BEFORE reading config, so `vi`-ing
    # api_key_helper.sh / auth.json persists to secrets.enc and survives this
    # re-render instead of being clobbered. Terminal edits and the Web UI now
    # go through the same source of truth.
    _sync_disk_api_key(owner_user_id, harness)
    config = get_owner_config(owner_user_id, harness)
    env: dict[str, str] = {}
    if harness == "claude":
        # One source of truth: prefer the providers.json default pool (what the
        # terminal `claude-<user>` uses), so a key/base/model/1M set via add,
        # probe, a hand edit, or the web all reach MOSS-spawned sessions too.
        # Strict fallback: only override when the pool carries a real key.
        _pool = _providers_default_pool(owner_user_id)
        if _pool.get("api_key") and not _looks_redacted(str(_pool.get("api_key"))):
            config = {**config, **{k: _pool[k] for k in ("api_key", "base_url", "model", "context_window") if _pool.get(k)}}
        home = isolated_owner_harness_home(owner_user_id, "claude")
        _write_claude_home(home, config, owner_user_id)
        env["CLAUDE_CONFIG_DIR"] = home
        env["ANTHROPIC_CONFIG_DIR"] = home
        global_env = _read_global_claude_env()
        base_url = config.get("base_url") or os.environ.get("ANTHROPIC_BASE_URL") or global_env.get("ANTHROPIC_BASE_URL")
        model = config.get("model") or os.environ.get("ANTHROPIC_MODEL") or global_env.get("ANTHROPIC_MODEL")
        if base_url:
            env["ANTHROPIC_BASE_URL"] = EBILL.anthropic_api_root(base_url)
        if model:
            context_window = str(config.get("context_window") or "").strip()
            try:
                use_1m = int(context_window) >= 1_000_000
            except ValueError:
                use_1m = False
            env["ANTHROPIC_MODEL"] = f"{model}[1m]" if use_1m and "[1m]" not in model.lower() else model
    elif harness == "codex":
        home = isolated_owner_harness_home(owner_user_id, "codex")
        _write_codex_home(home, config, work_dir, owner_user_id)
        env["CODEX_HOME"] = home
        env["CODEX_CONFIG_DIR"] = home
        if config.get("api_key"):
            env["OPENAI_API_KEY"] = config["api_key"]
            env["CODEX_API_KEY"] = config["api_key"]
        if config.get("base_url"):
            env["CODEX_BASE_URL"] = EBILL.openai_api_root(config["base_url"])
        if config.get("model"):
            env["CODEX_MODEL"] = config["model"]
    elif harness == "hermes":
        # Keep the user's native HERMES_HOME (~/.hermes) intact so OAuth login,
        # skills, memory, and state.db stay unified with terminal sessions.
        # Hermes has no per-launch hook config, so the lifecycle hook lives in the
        # native config.yaml (insertion-only, verified, idempotent; see hermes_hooks).
        try:
            from .services.hermes_hooks import install_hermes_lifecycle_hooks
            install_hermes_lifecycle_hooks()
        except Exception:  # noqa: BLE001 - never block a launch on hook registration
            pass
        if config.get("model"):
            env["MOSS_HERMES_MODEL"] = str(config["model"])
        if config.get("provider"):
            env["MOSS_HERMES_PROVIDER"] = str(config["provider"])
        if config.get("base_url"):
            env["MOSS_HERMES_BASE_URL"] = str(config["base_url"])
        if config.get("api_key"):
            env["MOSS_HERMES_API_KEY"] = str(config["api_key"])
    return {k: v for k, v in env.items() if v}
