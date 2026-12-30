"""Settings API — model service URL configuration."""

import json
import os
import re

import requests
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..agent_secrets import (
    get_isolated_readiness,
    get_owner_config_mode,
    get_system_config_summary,
    launch_env,
    list_owner_config,
    set_owner_config,
    set_owner_config_mode,
)
from ..auth import current_user
from ..ownership import is_local_operator
from ..providers import EBILL

router = APIRouter()

PORTS_FILE = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "ports.json")
CLAUDE_SETTINGS = os.path.expanduser("~/.claude/settings.json")
CLAUDE_KEY_HELPER = os.path.expanduser("~/.claude/anthropic_key.sh")
CODEX_CONFIG = os.path.expanduser("~/.codex/config.toml")
CODEX_AUTH = os.path.expanduser("~/.codex/auth.json")


def _read_ports():
    if os.path.isfile(PORTS_FILE):
        with open(PORTS_FILE) as f:
            return json.load(f)
    return {}


def _write_ports(data):
    os.makedirs(os.path.dirname(PORTS_FILE), exist_ok=True)
    with open(PORTS_FILE, "w") as f:
        json.dump(data, f)


def _health_check(url: str) -> dict:
    try:
        s = requests.Session()
        s.trust_env = False
        resp = s.get(f"{url.rstrip('/')}/health", timeout=3)
        if resp.status_code == 200:
            try:
                return {"reachable": True, "detail": resp.json()}
            except Exception:
                return {"reachable": True, "detail": "OK (no JSON body)"}
        return {"reachable": False, "detail": f"HTTP {resp.status_code}"}
    except Exception as e:
        return {"reachable": False, "detail": str(e)}


@router.get("/api/settings/models")
async def get_model_settings():
    ports = _read_ports()
    voice_url = ports.get("voice_url", f"http://127.0.0.1:{ports['voice']}" if ports.get("voice") else "")
    summary_url = ports.get("summary_url", f"http://127.0.0.1:{ports['summary']}" if ports.get("summary") else "")
    return JSONResponse({
        "voice_url": voice_url,
        "summary_url": summary_url,
    })


class ModelURLs(BaseModel):
    voice_url: str = ""
    summary_url: str = ""


@router.post("/api/settings/models")
async def set_model_settings(body: ModelURLs):
    results = {}
    if body.voice_url:
        results["voice"] = _health_check(body.voice_url)
        if not results["voice"]["reachable"]:
            return JSONResponse({"ok": False, "error": f"Voice server not reachable: {body.voice_url}", "results": results}, status_code=400)
    if body.summary_url:
        results["summary"] = _health_check(body.summary_url)
        if not results["summary"]["reachable"]:
            return JSONResponse({"ok": False, "error": f"Summary server not reachable: {body.summary_url}", "results": results}, status_code=400)

    ports = _read_ports()
    if body.voice_url:
        ports["voice_url"] = body.voice_url
    elif "voice_url" in ports:
        del ports["voice_url"]
    if body.summary_url:
        ports["summary_url"] = body.summary_url
    elif "summary_url" in ports:
        del ports["summary_url"]
    _write_ports(ports)

    # Update env for current process
    if body.voice_url:
        os.environ["VOICE_SERVER_URL"] = body.voice_url
    if body.summary_url:
        os.environ["SUMMARY_SERVER_URL"] = body.summary_url

    return JSONResponse({"ok": True, "results": results})


@router.post("/api/settings/models/check")
async def check_model_url(body: ModelURLs):
    results = {}
    if body.voice_url:
        results["voice"] = _health_check(body.voice_url)
    if body.summary_url:
        results["summary"] = _health_check(body.summary_url)
    return JSONResponse(results)


# --- Agent config (per logical owner + harness) ---

def _read_claude_settings():
    if os.path.isfile(CLAUDE_SETTINGS):
        with open(CLAUDE_SETTINGS) as f:
            return json.load(f)
    return {}


def _write_claude_settings(data):
    os.makedirs(os.path.dirname(CLAUDE_SETTINGS), exist_ok=True)
    with open(CLAUDE_SETTINGS, "w") as f:
        json.dump(data, f, indent=2)


def _read_codex_config():
    if not os.path.isfile(CODEX_CONFIG):
        return {}
    result = {"model_provider": "", "model": "", "base_url": "", "api_key": ""}
    with open(CODEX_CONFIG) as f:
        content = f.read()
    m = re.search(r'^model_provider\s*=\s*"([^"]*)"', content, re.MULTILINE)
    if m:
        result["model_provider"] = m.group(1)
    m = re.search(r'^model\s*=\s*"([^"]*)"', content, re.MULTILINE)
    if m:
        result["model"] = m.group(1)
    # Find base_url under model_providers section
    m = re.search(r'base_url\s*=\s*"([^"]*)"', content)
    if m:
        result["base_url"] = m.group(1)
    # API key from env or CODEX_API_KEY
    result["api_key"] = os.environ.get("OPENAI_API_KEY", "")
    return result


def _write_codex_config(base_url: str, model: str, provider: str, api_key: str):
    os.makedirs(os.path.dirname(CODEX_CONFIG), exist_ok=True)
    if os.path.isfile(CODEX_CONFIG):
        with open(CODEX_CONFIG) as f:
            content = f.read()
    else:
        content = ""

    def _set_top_level(content, key, value):
        pattern = rf'^{key}\s*=\s*"[^"]*"'
        replacement = f'{key} = "{value}"'
        if re.search(pattern, content, re.MULTILINE):
            content = re.sub(pattern, replacement, content, count=1, flags=re.MULTILINE)
        else:
            content = f'{key} = "{value}"\n' + content
        return content

    if provider:
        content = _set_top_level(content, "model_provider", provider)
    if model:
        content = _set_top_level(content, "model", model)

    # Ensure the provider section exists with the fields Codex 0.139 requires.
    # wire_api MUST be "responses" — "chat" was removed and errors on load.
    if provider:
        section = f"[model_providers.{provider}]"
        if section not in content:
            content = content.rstrip() + (
                f"\n\n{section}\n"
                f'name = "{provider}"\n'
                f'base_url = "{base_url}"\n'
                f'wire_api = "responses"\n'
                f"request_max_retries = 4\n"
                f"stream_max_retries = 10\n"
            )
        else:
            # Normalise base_url + wire_api within the existing section.
            if base_url:
                if re.search(r'base_url\s*=\s*"[^"]*"', content):
                    content = re.sub(r'base_url\s*=\s*"[^"]*"', f'base_url = "{base_url}"', content, count=1)
                else:
                    content = content.replace(section, f'{section}\nbase_url = "{base_url}"')
            if re.search(r'wire_api\s*=\s*"[^"]*"', content):
                content = re.sub(r'wire_api\s*=\s*"[^"]*"', 'wire_api = "responses"', content, count=1)
            else:
                content = content.replace(section, f'{section}\nwire_api = "responses"')

    with open(CODEX_CONFIG, "w") as f:
        f.write(content)

    # Persist the key to auth.json (mirrors how Claude stores its token), not
    # just the live process env — Codex reads OPENAI_API_KEY from auth.json.
    if api_key:
        os.makedirs(os.path.dirname(CODEX_AUTH), exist_ok=True)
        with open(CODEX_AUTH, "w") as f:
            json.dump({"OPENAI_API_KEY": api_key}, f)
        os.chmod(CODEX_AUTH, 0o600)
        os.environ["OPENAI_API_KEY"] = api_key


class AgentModelsProbe(BaseModel):
    harness: str = "claude"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    verify: bool = False
    search: str = ""


@router.post("/api/settings/agents/models")
async def probe_agent_models(body: AgentModelsProbe, request: Request):
    """List models the current owner's gateway offers for a harness.

    Session-independent probe used by the Settings panel to populate the
    default-model dropdown, so users pick from live /models instead of
    hand-writing a model id.  Delegates to the shared probe core.
    """
    from ..services.agents.model_probe import probe_harness_models_list

    user = current_user(request)
    result = probe_harness_models_list(
        harness=(body.harness or "").strip().lower(),
        base_url=body.base_url,
        api_key=body.api_key,
        model=body.model,
        verify_model=body.verify,
        search=body.search,
        owner_user_id=user.user_id,
    )
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


class ConfigModeBody(BaseModel):
    mode: str = "system"


@router.get("/api/settings/config-mode")
async def get_config_mode(request: Request):
    user = current_user(request)
    info = get_owner_config_mode(user.user_id)
    return JSONResponse({
        "ok": True,
        "owner": user.public(),
        "config_mode": info["mode"],
        "config_mode_chosen": info["chosen"],
        "needs_config_choice": info["needs_choice"],
        "has_saved_secrets": info["has_saved_secrets"],
        "system_paths": get_system_config_summary(),
        "isolated_readiness": get_isolated_readiness(user.user_id),
    })


@router.post("/api/settings/config-mode")
async def update_config_mode(body: ConfigModeBody, request: Request):
    user = current_user(request)
    try:
        info = set_owner_config_mode(user.user_id, body.mode, chosen=True)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({
        "ok": True,
        "owner": user.public(),
        "config_mode": info["mode"],
        "config_mode_chosen": info["chosen"],
        "needs_config_choice": info["needs_choice"],
        "has_saved_secrets": info["has_saved_secrets"],
        "system_paths": get_system_config_summary(),
        "isolated_readiness": get_isolated_readiness(user.user_id),
    })


@router.get("/api/settings/agents")
async def get_agent_settings(request: Request):
    user = current_user(request)
    per_owner = list_owner_config(user.user_id)
    mode_info = get_owner_config_mode(user.user_id)
    claude = _read_claude_settings()
    claude_env = claude.get("env", {})
    codex = _read_codex_config()
    return JSONResponse({
        "owner": user.public(),
        "config_mode": mode_info["mode"],
        "config_mode_chosen": mode_info["chosen"],
        "needs_config_choice": mode_info["needs_choice"],
        "system_paths": get_system_config_summary(),
        "isolated_readiness": get_isolated_readiness(user.user_id),
        "claude": {
            "base_url": per_owner["claude"].get("base_url") or claude_env.get("ANTHROPIC_BASE_URL", ""),
            "api_key": per_owner["claude"].get("api_key", ""),
            "has_api_key": per_owner["claude"].get("has_api_key", False),
            "model": per_owner["claude"].get("model") or claude_env.get("ANTHROPIC_MODEL", ""),
            "context_window": per_owner["claude"].get("context_window", ""),
        },
        "codex": {
            "base_url": per_owner["codex"].get("base_url") or codex.get("base_url", ""),
            "api_key": per_owner["codex"].get("api_key", ""),
            "has_api_key": per_owner["codex"].get("has_api_key", False),
            "model": per_owner["codex"].get("model") or codex.get("model", ""),
            "model_provider": per_owner["codex"].get("provider") or codex.get("model_provider", ""),
        },
        "agy": dict(per_owner.get("agy", {})),
        "hermes": {
            "base_url": per_owner.get("hermes", {}).get("base_url", ""),
            "api_key": per_owner.get("hermes", {}).get("api_key", ""),
            "has_api_key": per_owner.get("hermes", {}).get("has_api_key", False),
            "model": per_owner.get("hermes", {}).get("model", ""),
            "provider": per_owner.get("hermes", {}).get("provider", ""),
        },
    })


class AgentConfig(BaseModel):
    claude_base_url: str = ""
    claude_api_key: str = ""
    claude_model: str = ""
    claude_context_window: str = ""
    codex_base_url: str = ""
    codex_api_key: str = ""
    codex_model: str = ""
    codex_provider: str = ""
    agy_api_key: str = ""
    agy_model: str = ""
    hermes_base_url: str = ""
    hermes_api_key: str = ""
    hermes_model: str = ""
    hermes_provider: str = ""


@router.post("/api/settings/agents")
async def set_agent_settings(body: AgentConfig, request: Request):
    user = current_user(request)
    # Store per-owner values for future sessions. We intentionally do not write
    # shared ~/.claude or ~/.codex configs here.
    if body.claude_base_url or body.claude_api_key or body.claude_model or body.claude_context_window:
        set_owner_config(user.user_id, "claude", {
            "base_url": body.claude_base_url,
            "api_key": body.claude_api_key,
            "model": body.claude_model,
            "context_window": body.claude_context_window,
        })

    if body.codex_base_url or body.codex_api_key or body.codex_model:
        default_provider = EBILL.provider_id if EBILL.has_trusted_host(body.codex_base_url or "") else "custom"
        set_owner_config(user.user_id, "codex", {
            "base_url": body.codex_base_url,
            "api_key": body.codex_api_key,
            "model": body.codex_model,
            "provider": body.codex_provider or default_provider,
        })

    if {"agy_api_key", "agy_model"} & body.model_fields_set:
        agy_values = {}
        if "agy_api_key" in body.model_fields_set:
            agy_values["api_key"] = body.agy_api_key
        if "agy_model" in body.model_fields_set:
            agy_values["model"] = body.agy_model
        set_owner_config(user.user_id, "agy", agy_values)
    if {"hermes_base_url", "hermes_api_key", "hermes_model", "hermes_provider"} & body.model_fields_set:
        hermes_values = {}
        if "hermes_base_url" in body.model_fields_set:
            hermes_values["base_url"] = body.hermes_base_url
        if "hermes_api_key" in body.model_fields_set:
            hermes_values["api_key"] = body.hermes_api_key
        if "hermes_model" in body.model_fields_set:
            hermes_values["model"] = body.hermes_model
        if "hermes_provider" in body.model_fields_set:
            hermes_values["provider"] = body.hermes_provider
        set_owner_config(user.user_id, "hermes", hermes_values)

    set_owner_config_mode(user.user_id, "isolated", chosen=True)
    return JSONResponse({"ok": True})


class QuickKeySwitch(BaseModel):
    api_key: str
    base_url: str = ""


@router.post("/api/settings/key")
async def quick_switch_key(body: QuickKeySwitch, request: Request):
    """Quick API key switch — updates key helper + settings in one call (admin only)."""
    if not current_user(request).is_admin:
        return JSONResponse({"ok": False, "error": "Admin privileges required"}, status_code=403)
    if not body.api_key:
        return JSONResponse({"ok": False, "error": "api_key is required"}, status_code=400)

    # Update key helper script
    os.makedirs(os.path.dirname(CLAUDE_KEY_HELPER), exist_ok=True)
    import shlex
    with open(CLAUDE_KEY_HELPER, "w") as f:
        # shell-quote so quotes/backticks/$() in the key cannot inject commands
        f.write("printf '%s\\n' " + shlex.quote(body.api_key) + "\n")
    os.chmod(CLAUDE_KEY_HELPER, 0o700)

    # Update settings.json env
    settings = _read_claude_settings()
    env = settings.setdefault("env", {})
    env["ANTHROPIC_AUTH_TOKEN"] = body.api_key
    if body.base_url:
        env["ANTHROPIC_BASE_URL"] = body.base_url
    _write_claude_settings(settings)

    # Validate the key works
    current_base = env.get("ANTHROPIC_BASE_URL", "")
    validation = None
    if current_base:
        try:
            s = requests.Session()
            s.trust_env = False
            resp = s.get(
                EBILL.models_url(current_base),
                headers={"Authorization": f"Bearer {body.api_key}"},
                timeout=5,
            )
            if resp.status_code == 200:
                models = [m["id"] for m in resp.json().get("data", [])]
                validation = {"valid": True, "models": len(models), "sample": models[:5]}
            else:
                err = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else resp.text[:200]
                validation = {"valid": False, "error": err}
        except Exception as e:
            validation = {"valid": False, "error": str(e)}

    return JSONResponse({"ok": True, "validation": validation})


_HARNESS_SPECS: tuple[dict, ...] = (
    {"id": "claude", "label": "Claude Code", "color": "var(--accent)"},
    {"id": "codex", "label": "Codex", "color": "var(--codex-heading, #10a37f)"},
    {"id": "agy", "label": "Antigravity (AGY)", "color": "var(--cyan)"},
    {"id": "hermes", "label": "Hermes Agent", "color": "var(--purple)"},
)
_HARNESS_IDS = {spec["id"] for spec in _HARNESS_SPECS}


def _subprocess_env() -> dict[str, str]:
    """Preserve user shell environment and proxies without clobbering."""
    env = os.environ.copy()
    if env.get("HTTP_PROXY") and not env.get("http_proxy"):
        env["http_proxy"] = env["HTTP_PROXY"]
    if env.get("HTTPS_PROXY") and not env.get("https_proxy"):
        env["https_proxy"] = env["HTTPS_PROXY"]
    return env


def _parse_cli_version(harness: str, stdout: str, stderr: str = "") -> str:
    import re

    combined = "\n".join(part for part in (stdout, stderr) if part).strip()
    if not combined:
        return "unknown"
    lines = [line.strip() for line in combined.splitlines() if line.strip()]
    if harness == "hermes":
        for line in lines:
            if "hermes" in line.lower():
                m = re.search(r"\bv?(\d+\.\d+\.\d+(?:[-+.\w]*)?)", line)
                if m:
                    return m.group(1)
    for line in lines:
        low = line.lower()
        if low.startswith("could not ") or low.startswith("warning") or low.startswith("[blocked]"):
            continue
        m = re.search(r"\bv?(\d+\.\d+\.\d+(?:[-+.\w]*)?)", line)
        if m:
            return m.group(1)
    return lines[0].split()[0] if lines else "unknown"


def _resolve_harness_cli(harness: str) -> list[str] | None:
    from ..paths import find_claude_bin
    from ..sessions.tooling import _which_tool, find_hermes_bin

    if harness == "claude":
        bin_path = find_claude_bin() or _which_tool("claude")
        return [bin_path] if bin_path else None
    if harness == "codex":
        bin_path = os.environ.get("MOSS_CODEX_BIN") or _which_tool("codex")
        return [bin_path] if bin_path else None
    if harness == "agy":
        bin_path = os.environ.get("MOSS_AGY_BIN") or _which_tool("agy")
        return [bin_path] if bin_path else None
    if harness == "hermes":
        bin_path = find_hermes_bin()
        return [bin_path] if bin_path else None
    return None


def _npm_prefix_for(cli: list[str] | None, pkg: str) -> str | None:
    """Infer the npm --prefix owning `cli` so updates target the exact binary MOSS runs."""
    from pathlib import Path

    if not cli:
        return None
    bin_path = Path(cli[0])
    if bin_path.parent.name != "bin":
        return None
    prefix = bin_path.parent.parent
    if (prefix / "lib" / "node_modules" / pkg).exists():
        return str(prefix)
    return None


def _build_harness_update_cmd(harness: str, cli: list[str] | None) -> tuple[list[str] | None, str | None]:
    """Return (command, cwd) for updating or installing a harness CLI."""
    from ..sessions.tooling import _which_tool

    if harness == "claude":
        npm = _which_tool("npm") or "npm"
        pkg = "@anthropic-ai/claude-code"
        prefix = _npm_prefix_for(cli, pkg)
        cmd = [npm, "update", "-g"] + (["--prefix", prefix] if prefix else []) + [pkg]
        return cmd, None
    if harness == "codex":
        npm = _which_tool("npm") or "npm"
        pkg = "@openai/codex"
        prefix = _npm_prefix_for(cli, pkg)
        cmd = [npm, "update", "-g"] + (["--prefix", prefix] if prefix else []) + [pkg]
        return cmd, None
    if harness == "agy":
        return (cli + ["update"], None) if cli else (None, None)
    if harness == "hermes":
        return (cli + ["update", "--yes", "--no-gateway-restart"], None) if cli else (None, None)
    return None, None


def _probe_harness_version(harness: str) -> dict:
    import subprocess as sp

    spec = next((s for s in _HARNESS_SPECS if s["id"] == harness), {"id": harness, "label": harness})
    cli = _resolve_harness_cli(harness)
    update_cmd, _ = _build_harness_update_cmd(harness, cli)
    base = {
        "id": spec["id"],
        "label": spec["label"],
        "installed": bool(cli),
        "version": "not installed",
        "path": cli[-1] if cli else "",
        "can_update": bool(update_cmd),
    }
    if not cli:
        return base
    try:
        proc = sp.run(
            cli + ["--version"],
            capture_output=True,
            text=True,
            timeout=6,
            env=_subprocess_env(),
        )
        if proc.returncode == 0:
            base["version"] = _parse_cli_version(harness, proc.stdout, proc.stderr)
        else:
            parsed = _parse_cli_version(harness, proc.stdout, proc.stderr)
            base["version"] = parsed if parsed != "unknown" else "unknown"
    except Exception:
        base["version"] = "unknown"
    return base


async def _run_harness_update(harness: str) -> dict:
    import asyncio
    import subprocess as sp

    old_info = await asyncio.to_thread(_probe_harness_version, harness)
    cli = await asyncio.to_thread(_resolve_harness_cli, harness)
    cmd, cwd = _build_harness_update_cmd(harness, cli)
    if not cmd:
        return {
            "ok": False,
            "harness": harness,
            "installed": old_info["installed"],
            "old_version": old_info["version"],
            "new_version": old_info["version"],
            "updated": False,
            "output": "",
            "error": f"{old_info['label']} 未安装或不支持自动更新",
        }

    try:
        proc = await asyncio.to_thread(
            sp.run,
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=180,
            env=_subprocess_env(),
        )
    except sp.TimeoutExpired:
        return {
            "ok": False,
            "harness": harness,
            "installed": old_info["installed"],
            "old_version": old_info["version"],
            "new_version": old_info["version"],
            "updated": False,
            "output": "",
            "error": "更新超时（超过 180 秒）",
        }
    except Exception as exc:
        return {
            "ok": False,
            "harness": harness,
            "installed": old_info["installed"],
            "old_version": old_info["version"],
            "new_version": old_info["version"],
            "updated": False,
            "output": "",
            "error": str(exc),
        }

    new_info = await asyncio.to_thread(_probe_harness_version, harness)
    success = proc.returncode == 0
    raw_out = (proc.stdout or "").strip() if success else ((proc.stderr or "").strip() or (proc.stdout or "").strip())
    return {
        "ok": success,
        "harness": harness,
        "installed": new_info["installed"],
        "old_version": old_info["version"],
        "new_version": new_info["version"],
        "updated": old_info["version"] != new_info["version"],
        "output": raw_out[-500:],
        "error": "" if success else (raw_out.splitlines()[-1][:200] if raw_out else f"exit code {proc.returncode}"),
    }


@router.get("/api/harness-versions")
async def get_harness_versions():
    import asyncio

    results = await asyncio.gather(*(asyncio.to_thread(_probe_harness_version, s["id"]) for s in _HARNESS_SPECS))
    return JSONResponse({"ok": True, "harnesses": list(results)})


@router.post("/api/harness-update/{harness}")
async def update_harness(harness: str, request: Request):
    if not current_user(request).is_admin:
        return JSONResponse({"ok": False, "error": "Admin privileges required"}, status_code=403)
    key = (harness or "").strip().lower()
    if key not in _HARNESS_IDS:
        return JSONResponse({"ok": False, "error": f"Unknown harness: {harness}"}, status_code=400)
    return JSONResponse(await _run_harness_update(key))


@router.get("/api/claude-version")
async def get_claude_version():
    import asyncio

    info = await asyncio.to_thread(_probe_harness_version, "claude")
    return JSONResponse({"version": info["version"]})


@router.post("/api/update-claude")
async def update_claude(request: Request):
    if not current_user(request).is_admin:
        return JSONResponse({"ok": False, "error": "Admin privileges required"}, status_code=403)
    return JSONResponse(await _run_harness_update("claude"))


# --- WeChat mobile push notifications (per owner) ---

class WechatNotifyBody(BaseModel):
    enabled: bool | None = None
    provider: str | None = None
    secret: str | None = None
    clear_secret: bool = False
    notify_completed: bool | None = None
    notify_waiting: bool | None = None
    only_when_away: bool | None = None
    public_url: str | None = None


class WechatNotifyTestBody(BaseModel):
    provider: str = ""
    secret: str = ""
    public_url: str = ""


@router.get("/api/settings/wechat-notify")
async def get_wechat_notify_settings(request: Request):
    from ..services.wechat_notifier import get_wechat_config
    user = current_user(request)
    return JSONResponse({"ok": True, **get_wechat_config(user.user_id)})


@router.post("/api/settings/wechat-notify")
async def save_wechat_notify_settings(body: WechatNotifyBody, request: Request):
    from ..services.wechat_notifier import set_wechat_config
    user = current_user(request)
    try:
        cfg = set_wechat_config(
            user.user_id,
            enabled=body.enabled,
            provider=body.provider,
            secret=body.secret,
            clear_secret=body.clear_secret,
            notify_completed=body.notify_completed,
            notify_waiting=body.notify_waiting,
            only_when_away=body.only_when_away,
            public_url=body.public_url,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, **cfg})


@router.post("/api/settings/wechat-notify/test")
async def test_wechat_notify_settings(body: WechatNotifyTestBody, request: Request):
    import asyncio
    from datetime import datetime
    from ..services.wechat_notifier import get_wechat_config, send_wechat_message

    user = current_user(request)
    saved = get_wechat_config(user.user_id, include_secret=True)
    provider = (body.provider or saved["provider"] or "pushplus").strip().lower()
    raw_secret = (body.secret or "").strip()
    if not raw_secret or raw_secret == "***" or "..." in raw_secret:
        raw_secret = saved.get("secret") or ""
    public_url = (body.public_url or saved.get("public_url") or "").strip().rstrip("/")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    md_lines = [
        "这是一条来自 **MOSS** 的测试推送。",
        "",
        f"配置生效后，任务完成或需要你确认时，你的微信都会收到提醒。（{now_str}）",
    ]
    if public_url:
        md_lines.append(f"\n[打开 MOSS]({public_url})")

    result = await asyncio.to_thread(
        send_wechat_message,
        provider,
        raw_secret,
        "MOSS 微信通知测试成功",
        "\n".join(md_lines),
    )
    return JSONResponse(result, status_code=200 if result.get("ok") else 400)
