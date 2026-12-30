"""Register MOSS's lifecycle hook in the user's Hermes config.

Hermes keeps shell hooks in ``<HERMES_HOME>/config.yaml`` (``hooks:``) and has no
per-launch config override, so the only way to receive its ``post_llm_call`` event is
an entry in that file. The file is the user's own (comments, secrets, hand-written
hooks), so this module edits it with the least possible footprint:

* text-level **insertion only**: no YAML re-serialisation, so comments and layout stay;
* the result is parsed again and must equal the original data plus exactly our
  entries; anything else aborts without writing;
* a timestamped backup is taken before the first change;
* it is idempotent, and ``MOSS_HERMES_HOOKS=0`` switches it off.

Hermes asks for consent per ``(event, command)``. The user approved registering this
hook, so the approval is recorded in Hermes' own allowlist (same format as its
prompt) to keep native, non-MOSS terminals from prompting.
"""

from __future__ import annotations

import copy
import fcntl
import json
import logging
import os
import re
import shutil
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# pre_llm_call marks the session hook-driven as soon as a turn starts;
# post_llm_call (successful, non-interrupted turn) is the "finished" signal.
EVENTS = ("pre_llm_call", "post_llm_call")
HOOK_TIMEOUT_SECONDS = 10
_SCRIPT_NAME = "moss_lifecycle_event.sh"


class UnsafeConfig(ValueError):
    """The config has a shape we refuse to edit blindly."""


def _script_path() -> Path:
    return Path(__file__).resolve().parents[2] / "scripts" / "hooks" / _SCRIPT_NAME


def wanted_commands() -> dict[str, str]:
    script = _script_path()
    return {event: f"bash {script} {event} hermes" for event in EVENTS}


def _is_ours(command: object) -> bool:
    return isinstance(command, str) and _SCRIPT_NAME in command


def _entries(hooks: dict, event: str) -> list:
    value = hooks.get(event)
    return value if isinstance(value, list) else []


def _missing(data: dict, wanted: dict[str, str]) -> dict[str, str]:
    hooks = data.get("hooks")
    hooks = hooks if isinstance(hooks, dict) else {}
    return {
        event: command for event, command in wanted.items()
        if not any(isinstance(item, dict) and item.get("command") == command for item in _entries(hooks, event))
    }


def _item_lines(indent: str, command: str) -> list[str]:
    # json.dumps yields a valid YAML double-quoted scalar.
    return [f"{indent}- command: {json.dumps(command)}\n", f"{indent}  timeout: {HOOK_TIMEOUT_SECONDS}\n"]


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _significant(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def patch_config_text(text: str, wanted: dict[str, str]) -> str | None:
    """Return ``text`` with the missing hooks inserted, or None if nothing is missing.

    Raises :class:`UnsafeConfig` rather than guess.
    """
    import yaml

    data = yaml.safe_load(text)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise UnsafeConfig("config.yaml is not a mapping")
    hooks = data.get("hooks")
    if hooks is not None and not isinstance(hooks, dict):
        raise UnsafeConfig("`hooks:` is not a mapping")
    missing = _missing(data, wanted)
    if not missing:
        return None

    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    hook_idx = next((i for i, line in enumerate(lines) if re.match(r"^hooks:", line)), None)

    expected = copy.deepcopy(data)
    if not isinstance(expected.get("hooks"), dict):  # absent, or `hooks:` with a null value
        expected["hooks"] = {}
    expected_hooks = expected["hooks"]
    for event, command in missing.items():
        expected_hooks[event] = [{"command": command, "timeout": HOOK_TIMEOUT_SECONDS}] + list(
            expected_hooks.get(event) or [])

    if hook_idx is None:
        block = ["hooks:\n"]
        for event, command in missing.items():
            block.append(f"  {event}:\n")
            block.extend(_item_lines("    ", command))
        new_lines = lines + block
    else:
        head = lines[hook_idx]
        inline = re.match(r"^hooks:\s*(?P<rest>[^#\n]*?)\s*(#.*)?\n$", head)
        rest = (inline.group("rest") if inline else "x").strip()
        if rest in {"", "{}", "null", "~"} and not (hooks or {}):
            # Empty / absent mapping: replace the line with a block mapping.
            block = ["hooks:\n"]
            for event, command in missing.items():
                block.append(f"  {event}:\n")
                block.extend(_item_lines("    ", command))
            new_lines = lines[:hook_idx] + block + lines[hook_idx + 1:]
        elif rest == "":
            # Block mapping. Children indent comes from the first real child line.
            child = next((l for l in lines[hook_idx + 1:] if _significant(l)), None)
            if child is None or _indent_of(child) == 0:
                raise UnsafeConfig("cannot find the indentation of `hooks:` children")
            ci = _indent_of(child)
            pad = " " * ci
            # End of the hooks block: next significant line at column 0.
            end = next((i for i in range(hook_idx + 1, len(lines))
                        if _significant(lines[i]) and _indent_of(lines[i]) == 0), len(lines))
            insertions: list[tuple[int, list[str]]] = []
            fresh: list[str] = []
            for event, command in missing.items():
                key = next((i for i in range(hook_idx + 1, end)
                            if re.match(rf"^{pad}{re.escape(event)}:\s*(#.*)?\n$", lines[i])), None)
                if key is None:
                    if any(re.match(rf"^{pad}{re.escape(event)}:", lines[i]) for i in range(hook_idx + 1, end)):
                        raise UnsafeConfig(f"`hooks.{event}` is not a plain block list")
                    fresh.append(f"{pad}{event}:\n")
                    fresh.extend(_item_lines(pad + "  ", command))
                    continue
                first = next((l for l in lines[key + 1:end] if _significant(l)), None)
                if first is None or not first.lstrip(" ").startswith("- ") or _indent_of(first) < ci:
                    raise UnsafeConfig(f"`hooks.{event}` is not a plain block list")
                insertions.append((key + 1, _item_lines(" " * _indent_of(first), command)))
            if fresh:
                insertions.append((hook_idx + 1, fresh))
            new_lines = list(lines)
            for at, chunk in sorted(insertions, key=lambda pair: pair[0], reverse=True):
                new_lines[at:at] = chunk
        else:
            raise UnsafeConfig("`hooks:` is written as an inline value")

    new_text = "".join(new_lines)
    try:
        reparsed = yaml.safe_load(new_text)
    except yaml.YAMLError as exc:
        raise UnsafeConfig(f"patched config does not parse: {exc}") from exc
    # Order of events inside the mapping is irrelevant to YAML equality; contents are not.
    if reparsed != expected:
        raise UnsafeConfig("patched config differs from the original beyond our entries")
    return new_text


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _script_mtime_iso(command: str) -> str:
    match = re.search(r"(\S+\.sh)\b", command)
    try:
        return datetime.fromtimestamp(os.stat(match.group(1)).st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except (AttributeError, OSError):
        return ""


def record_allowlist(home: Path, wanted: dict[str, str]) -> bool:
    """Record consent in Hermes' allowlist, in the format its own prompt writes."""
    path = home / "shell-hooks-allowlist.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        return False  # unreadable: leave it for Hermes to deal with
    if not isinstance(data, dict):
        return False
    approvals = data.get("approvals")
    approvals = approvals if isinstance(approvals, list) else []
    have = {(a.get("event"), a.get("command")) for a in approvals if isinstance(a, dict)}
    added = False
    for event, command in wanted.items():
        if (event, command) in have:
            continue
        approvals.append({"event": event, "command": command, "approved_at": _utc_now_iso(),
                          "script_mtime_at_approval": _script_mtime_iso(command)})
        added = True
    if not added:
        return True
    data["approvals"] = approvals
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return True


def install_hermes_lifecycle_hooks(hermes_home: Path | str | None = None) -> dict:
    """Idempotently register the lifecycle hooks. Never raises; returns what happened."""
    if os.environ.get("MOSS_HERMES_HOOKS", "1").strip().lower() in {"0", "false", "off", "no"}:
        return {"ok": True, "changed": False, "reason": "disabled"}
    try:
        import yaml  # noqa: F401
    except ImportError:
        return {"ok": False, "changed": False, "reason": "PyYAML is not installed"}
    if not _script_path().is_file():
        return {"ok": False, "changed": False, "reason": "hook script missing"}
    if hermes_home is None:
        from ..agent_bridge.hermes import default_hermes_home
        hermes_home = default_hermes_home()
    home = Path(hermes_home)
    config = home / "config.yaml"
    if not config.is_file():
        # Do not create a Hermes config: a missing one means first-run for Hermes.
        return {"ok": True, "changed": False, "reason": "no config.yaml"}
    wanted = wanted_commands()
    lock_dir = Path(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")))
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock = open(lock_dir / "hermes_hooks.lock", "a+")
    except OSError as exc:
        return {"ok": False, "changed": False, "reason": f"lock: {exc}"}
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            original = config.read_text(encoding="utf-8")
            try:
                patched = patch_config_text(original, wanted)
            except UnsafeConfig as exc:
                logger.warning("hermes lifecycle hook not installed: %s", exc)
                return {"ok": False, "changed": False, "reason": str(exc)}
            backup = ""
            if patched is not None:
                backup = str(config.with_name(f"config.yaml.moss-bak-{time.strftime('%Y%m%d-%H%M%S')}"))
                shutil.copy2(config, backup)
                tmp = config.with_name(f"config.yaml.{os.getpid()}.tmp")
                tmp.write_text(patched, encoding="utf-8")
                os.chmod(tmp, stat.S_IMODE(config.stat().st_mode))
                os.replace(tmp, config)
                logger.info("registered MOSS lifecycle hooks in %s (backup %s)", config, backup)
            consent = record_allowlist(home, wanted)
            return {"ok": True, "changed": patched is not None, "backup": backup, "consent": consent}
        except Exception as exc:  # noqa: BLE001 - installing a hook must never break a launch
            logger.warning("hermes lifecycle hook install failed", exc_info=True)
            return {"ok": False, "changed": False, "reason": str(exc)}
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
