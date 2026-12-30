"""Per-session status line: model, effort and context usage, read from transcripts.

MOSS shows what the harness's own status line shows without touching any
harness configuration. Everything comes from the transcript the harness already
writes, plus a few whitelisted, non-secret variables of the live process.

Claude Code (``~/.claude/projects/<slug>/<sid>.jsonl``) mirrors Claude Code
2.1.258's status line payload:

* used tokens = ``input + cache_creation + cache_read`` of the last assistant
  usage, percent = ``round(used / window * 100)`` clamped to 0..100;
* window: ``DISABLE_COMPACT`` + ``CLAUDE_CODE_MAX_CONTEXT_TOKENS`` wins, then a
  ``[1m]`` main-loop model (unless ``CLAUDE_CODE_DISABLE_1M_CONTEXT``) means 1M,
  otherwise 200k. Claude's internal model catalogue checks cannot be reproduced
  outside the process, so that case is reported as ``windowSource="default"``.

The main-loop model name (which carries ``[1m]``) is not in assistant records,
which hold the API model id. Following Claude's own precedence it is taken from
the latest ``/model`` output in the transcript, else ``--model`` of the live
process, else ``ANTHROPIC_MODEL`` (process environment, then the ``env`` block
of ``settings.json``), else the ``settings.json`` ``model`` with aliases such as
``fable`` resolved through ``ANTHROPIC_DEFAULT_<ALIAS>_MODEL``.

Codex (``rollout-*.jsonl``): model and effort from the last ``turn_context``,
usage from the last ``token_count`` event, whose ``model_context_window`` is
exact.

The records needed can be far from the end of a file (``/model`` is typed once;
Codex writes ``turn_context`` only when a turn starts), so each file is scanned
incrementally: the first call reads it once, parsing only lines that pass a cheap
byte filter, and later calls read only the bytes appended since.
"""

from __future__ import annotations

import json
import os
import re
import threading

DEFAULT_WINDOW = 200_000
ONE_M_WINDOW = 1_000_000
_CHUNK = 1 << 20

_MODEL_CMD_RE = re.compile(r"(?:Set model to|Kept model as) `([^`]+)`")
_ENV_KEYS = ("ANTHROPIC_MODEL", "CLAUDE_CODE_DISABLE_1M_CONTEXT", "CLAUDE_CODE_MAX_CONTEXT_TOKENS", "DISABLE_COMPACT",
             "CLAUDE_CONFIG_DIR", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
             "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL")
_ALIASES = ("opus", "sonnet", "haiku", "fable")
# Bare aliases ("opus") and picker labels ("Opus 5.5"); group 2 is the version.
_LABEL_RE = re.compile(r"^(opus|sonnet|haiku|fable)(?:\s+(\d+(?:\.\d+)?))?$", re.IGNORECASE)
_TRUTHY = {"1", "true", "yes", "on"}


class _Scan:
    """Facts folded from one JSONL file, resumable from ``offset``."""

    __slots__ = ("inode", "offset", "facts", "lock")

    def __init__(self) -> None:
        self.inode = None
        self.offset = 0
        self.facts: dict = {}
        self.lock = threading.Lock()


_scans: dict[tuple[str, str], _Scan] = {}
_scans_lock = threading.Lock()


def _scan(kind: str, path: str, wanted, fold) -> dict | None:
    """Fold new complete lines of ``path`` into its facts and return a copy.

    ``wanted(line_bytes)`` is the cheap prefilter; ``fold(facts, record)`` updates
    facts from one parsed record. A truncated or replaced file is rescanned.
    """
    with _scans_lock:
        state = _scans.setdefault((kind, path), _Scan())
    with state.lock:
        try:
            with open(path, "rb") as f:
                stat = os.fstat(f.fileno())
                if state.inode != stat.st_ino or stat.st_size < state.offset:
                    state.inode, state.offset, state.facts = stat.st_ino, 0, {}
                f.seek(state.offset)
                carry = b""
                while True:
                    chunk = f.read(_CHUNK)
                    if not chunk:
                        break
                    lines = (carry + chunk).split(b"\n")
                    carry = lines.pop()  # incomplete last line: re-read next time
                    for line in lines:
                        state.offset += len(line) + 1
                        if not wanted(line):
                            continue
                        try:
                            record = json.loads(line)
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            continue
                        if isinstance(record, dict):
                            fold(state.facts, record)
        except OSError:
            return None
        return dict(state.facts)


def _process_env(pid: int) -> dict[str, str]:
    """Whitelisted, non-secret environment variables of a live process."""
    if not pid:
        return {}
    try:
        with open(f"/proc/{int(pid)}/environ", "rb") as f:
            entries = f.read().decode("utf-8", errors="replace").split("\0")
    except (OSError, ValueError):
        return {}
    env = {}
    for entry in entries:
        key, sep, value = entry.partition("=")
        if sep and key in _ENV_KEYS:
            env[key] = value
    return env


def _process_flag(pid: int, name: str) -> str:
    """Value of ``--<name> X`` / ``--<name>=X`` on a live process's command line."""
    if not pid:
        return ""
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as f:
            args = [a.decode("utf-8", errors="replace") for a in f.read().split(b"\0") if a]
    except (OSError, ValueError):
        return ""
    flag = f"--{name}"
    for i, arg in enumerate(args):
        if arg == flag and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return ""


def _process_model_flag(pid: int) -> str:
    return _process_flag(pid, "model")


def _claude_settings(config_dir: str, path: str = "") -> tuple[dict[str, str], str]:
    """Whitelisted ``env`` entries and the ``model`` of a Claude settings file.

    Defaults to ``<config_dir>/settings.json``; ``path`` reads another file such
    as the one passed with ``--settings``.
    """
    try:
        with open(path or os.path.join(config_dir, "settings.json"), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}, ""
    if not isinstance(data, dict):
        return {}, ""
    env = data.get("env") if isinstance(data.get("env"), dict) else {}
    return ({k: str(v) for k, v in env.items() if k in _ENV_KEYS and v is not None},
            str(data.get("model") or "").strip())


def _picker_options(path: str) -> dict[str, str]:
    """``/model`` picker label -> model id from a settings ``modelPicker``.

    Claude logs the picked option by its label without the " · 1M" tag
    (``Opus 4.8 · 1M`` is logged as ``Opus 4.8``), so index both forms.
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        options = data["modelPicker"]["options"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    out: dict[str, str] = {}
    for option in options if isinstance(options, list) else []:
        if not isinstance(option, dict):
            continue
        model, label = str(option.get("model") or ""), str(option.get("label") or "").strip()
        if model and label:
            out.setdefault(label.lower(), model)
            out.setdefault(re.sub(r"\s*·\s*1M$", "", label, flags=re.IGNORECASE).lower(), model)
    return out


def _resolve_label(model: str, env: dict[str, str]) -> str:
    """Map a ``/model`` picker label such as ``Opus 5.5`` to its model id.

    The picker reports the label of the family default it selected, not the id
    (which is what carries ``[1m]``). Resolve it through
    ``ANTHROPIC_DEFAULT_<FAMILY>_MODEL`` only when that id has the same version,
    so ``Opus 4.8`` is not mistaken for an ``opus-5-5`` default.
    """
    match = _LABEL_RE.match(model)
    if not match:
        return model
    family, version = match.group(1).lower(), match.group(2)
    default = env.get(f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL", "").strip()
    if not default:
        return model
    if version is None:
        return default
    # Compare the full version after the family name: "5" != "opus-5-5".
    found = re.search(rf"{family}[-_ ]?(\d+(?:[.-]\d+)*)", default, re.IGNORECASE)
    if found and found.group(1).replace("-", ".") == version:
        return default
    return model


def _main_model_name(command_model: str, flag_model: str, env: dict[str, str], settings_model: str) -> str:
    """The main-loop model as Claude names it (may be a picker label)."""
    return command_model or flag_model or env.get("ANTHROPIC_MODEL", "").strip() or settings_model



def _clamp_percent(used: int, window: int) -> int:
    return min(100, max(0, round(used / window * 100))) if window > 0 else 0


# ---------------------------------------------------------------- Claude Code

def _claude_wanted(line: bytes) -> bool:
    return (b'"usage"' in line and b'"assistant"' in line) or b"local-command-stdout" in line


_CLAUDE_SYNTHETIC_PREFIXES = (
    "This session is being continued from a previous conversation",
    "<local-command-",
    "<command-name>",
    "<task-notification>",
    "<system-reminder>",
)
_CLAUDE_TAG_STRIP_RE = re.compile(r"<([a-z-]+)>[\s\S]*?</\1>|</?[a-z-]+>", re.IGNORECASE)


def _extract_claude_user_preview(record: dict) -> str:
    """Return human-typed preview text from a Claude JSONL user record, or ''."""
    if (
        record.get("type") != "user"
        or record.get("isSidechain")
        or record.get("isCompactSummary")
        or record.get("isVisibleInTranscriptOnly")
        or record.get("isMeta")
    ):
        return ""
    msg = record.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    text = ""
    if isinstance(content, str):
        text = content.strip()
    elif isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = str(block.get("text") or "").strip()
                if t:
                    parts.append(t)
        text = "\n".join(parts).strip()
    if not text or text.startswith(_CLAUDE_SYNTHETIC_PREFIXES):
        return ""
    cleaned = _CLAUDE_TAG_STRIP_RE.sub(" ", text)
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned[:200] if cleaned else ""


def _claude_user_wanted(line: bytes) -> bool:
    return b'"user"' in line and b'"type"' in line


def _claude_user_fold(facts: dict, record: dict) -> None:
    preview = _extract_claude_user_preview(record)
    if preview:
        facts["lastUserMessage"] = preview


def claude_last_user_message(jsonl_path: str | None) -> str | None:
    """Incrementally find the latest real user prompt in a Claude JSONL transcript."""
    if not jsonl_path:
        return None
    facts = _scan("claude-user", jsonl_path, _claude_user_wanted, _claude_user_fold)
    if not facts:
        return None
    val = str(facts.get("lastUserMessage") or "").strip()
    return val or None


def _command_text(record: dict) -> str:
    content = record.get("content")
    if not isinstance(content, str):
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, str) and "<local-command-stdout>" in content else ""


def _claude_fold(facts: dict, record: dict, sidechain: bool = False) -> None:
    if record.get("type") == "assistant" and bool(record.get("isSidechain")) == sidechain:
        message = record.get("message")
        usage = message.get("usage") if isinstance(message, dict) else None
        model = str(message.get("model") or "") if isinstance(message, dict) else ""
        if isinstance(usage, dict) and model and not model.startswith("<"):
            facts["used"] = sum(int(usage.get(k) or 0) for k in
                                ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
            facts["apiModel"] = model
            facts["updatedAt"] = record.get("timestamp")
            effort = record.get("effort")
            facts["effort"] = effort if isinstance(effort, str) and effort else None
        return
    match = _MODEL_CMD_RE.search(_command_text(record))
    if match:
        facts["commandModel"] = match.group(1).strip()


def _claude_window(main_model: str, env: dict[str, str]) -> tuple[int, str]:
    if env.get("DISABLE_COMPACT", "").strip().lower() in _TRUTHY:
        try:
            limit = int(env.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS", ""))
        except ValueError:
            limit = 0
        if limit > 0:
            return limit, "env-max"
    disabled = env.get("CLAUDE_CODE_DISABLE_1M_CONTEXT", "").strip().lower() in _TRUTHY
    if main_model and "[1m]" in main_model.lower() and not disabled:
        return ONE_M_WINDOW, "model-1m"
    return DEFAULT_WINDOW, "default"


def claude_status(jsonl_path: str | None, pid: int = 0, *, sidechain: bool = False,
                  main_model: str | None = None) -> dict | None:
    """Status line for a Claude Code transcript, or None when it has no usage yet.

    ``sidechain=True`` reads a subagent transcript (every record is a sidechain);
    ``main_model`` then supplies the window hint, since subagent files carry no
    ``/model`` output.
    """
    if not jsonl_path:
        return None
    if sidechain:
        facts = _scan("claude-sidechain", jsonl_path, _claude_wanted,
                      lambda f, r: _claude_fold(f, r, sidechain=True))
    else:
        facts = _scan("claude", jsonl_path, _claude_wanted, _claude_fold)
    if not facts or "used" not in facts:
        return None
    process_env = _process_env(pid)
    config_dir = process_env.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    settings_env, settings_model = _claude_settings(config_dir)
    # MOSS launches pass the provider's model tiers through --settings (flag
    # settings outrank the user settings.json).
    # The MOSS launcher writes this overlay precisely because it must outrank
    # the ANTHROPIC_MODEL it also exports into the process env.
    flag_settings = _process_flag(pid, "settings")
    flag_env: dict[str, str] = {}
    picker: dict[str, str] = {}
    if flag_settings and not flag_settings.lstrip().startswith("{"):
        flag_env, flag_model = _claude_settings(config_dir, flag_settings)
        settings_model = flag_model or settings_model
        picker = _picker_options(flag_settings)
    env = {**settings_env, **process_env, **flag_env}
    if main_model is None:
        main_model = _main_model_name(facts.get("commandModel", ""), _process_model_flag(pid), env, settings_model)
    # Size the window from the resolved id ("Opus 5.5" -> "...[1m]") but keep
    # showing the name Claude itself shows.
    resolved = picker.get(main_model.strip().lower()) or _resolve_label(main_model, env)
    window, source = _claude_window(resolved, env)
    # A bare alias ("fable") says nothing, so show the id it resolved to.
    shown = resolved if main_model.lower() in _ALIASES else main_model
    status = {
        "model": shown or facts["apiModel"],
        "apiModel": facts["apiModel"],
        "contextTokens": facts["used"],
        "contextWindow": window,
        "contextPercent": _clamp_percent(facts["used"], window),
        "windowSource": source,
        "updatedAt": facts.get("updatedAt"),
    }
    if facts.get("effort"):
        status["effort"] = facts["effort"]
    return status


# ---------------------------------------------------------------------- Codex

def _codex_wanted(line: bytes) -> bool:
    return b'"turn_context"' in line or b'"token_count"' in line


def _codex_fold(facts: dict, record: dict) -> None:
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return
    if record.get("type") == "turn_context":
        if payload.get("model"):
            facts["model"] = str(payload["model"])
        effort = payload.get("effort") or payload.get("reasoning_effort")
        facts["effort"] = effort if isinstance(effort, str) and effort else None
    elif record.get("type") == "event_msg" and payload.get("type") == "token_count":
        info = payload.get("info")
        last = info.get("last_token_usage") if isinstance(info, dict) else None
        window = info.get("model_context_window") if isinstance(info, dict) else None
        if isinstance(last, dict) and isinstance(window, int) and window > 0:
            facts["used"] = int(last.get("input_tokens") or 0)
            facts["window"] = window
            facts["updatedAt"] = record.get("timestamp")


def _codex_turn_wanted(line: bytes) -> bool:
    return b'"task_started"' in line or b'"task_complete"' in line or b'"turn_aborted"' in line


def _codex_turn_fold(facts: dict, record: dict) -> None:
    payload = record.get("payload")
    if record.get("type") != "event_msg" or not isinstance(payload, dict):
        return
    kind = payload.get("type")
    if kind == "task_started":
        facts["running"] = True
        facts["startedAt"] = record.get("timestamp")
    elif kind in ("task_complete", "turn_aborted"):
        facts["running"] = False
        facts["completedAt"] = record.get("timestamp")
        reply = payload.get("last_agent_message")
        facts["reply"] = reply if kind == "task_complete" and isinstance(reply, str) else ""


def codex_turn(jsonl_path: str | None) -> dict | None:
    """Whether a Codex turn is in progress, from the rollout's own task events.

    Between two tool calls the TUI can look idle for a moment; the rollout's
    task_started / task_complete pair is the authoritative boundary. ``reply`` is
    the turn's final message, not the commentary written along the way.
    """
    if not jsonl_path:
        return None
    facts = _scan("codex-turn", jsonl_path, _codex_turn_wanted, _codex_turn_fold)
    if not facts or "running" not in facts:
        return None
    return {"running": bool(facts["running"]), "reply": facts.get("reply") or "",
            "completedAt": facts.get("completedAt"), "startedAt": facts.get("startedAt")}


def codex_status(jsonl_path: str | None) -> dict | None:
    """Status line for a Codex rollout, or None when nothing is recorded yet."""
    if not jsonl_path:
        return None
    facts = _scan("codex", jsonl_path, _codex_wanted, _codex_fold)
    if not facts:
        return None
    status: dict = {}
    if facts.get("model"):
        status["model"] = facts["model"]
    if facts.get("effort"):
        status["effort"] = facts["effort"]
    if "used" in facts:
        status.update({
            "contextTokens": facts["used"],
            "contextWindow": facts["window"],
            "contextPercent": _clamp_percent(facts["used"], facts["window"]),
            "windowSource": "codex",
            "updatedAt": facts.get("updatedAt"),
        })
    return status or None


# ------------------------------------------------ Shared model context windows

# Longest-key-first model context window catalog for harnesses whose transcripts
# record token usage without an explicit context_window_size field (native AGY,
# Hermes SQLite, and Pi rollouts without a models.json override).
_MODEL_CONTEXT_WINDOWS: tuple[tuple[str, int], ...] = tuple(sorted((
    # Gemini family (AGY reports 1048576 for Gemini 4, 524288 for Gemini 3.1 Pro)
    ("gemini-3.1-pro", 524_288),
    ("gemini-4", 1_048_576),
    ("gemini-3", 1_048_576),
    ("gemini-2.5", 1_048_576),
    ("gemini-2.0", 1_048_576),
    ("gemini-1.5", 1_048_576),
    ("gemini", 1_048_576),
    # Claude 4.6+ / 5.x / Fable / Mythos (1M in AGY & Hermes catalogs)
    ("claude-fable", 1_000_000),
    ("claude-mythos", 1_000_000),
    ("claude-opus-5", 1_000_000),
    ("claude-sonnet-5", 1_000_000),
    ("claude-opus-4-8", 1_000_000),
    ("claude-opus-4.8", 1_000_000),
    ("claude-opus-4-7", 1_000_000),
    ("claude-opus-4.7", 1_000_000),
    ("claude-opus-4-6", 1_000_000),
    ("claude-opus-4.6", 1_000_000),
    ("claude-sonnet-4-6", 1_000_000),
    ("claude-sonnet-4.6", 1_000_000),
    ("claude-opus-4", 200_000),
    ("claude-sonnet-4", 200_000),
    ("claude-haiku-4", 200_000),
    ("claude-haiku-5", 200_000),
    ("claude-3", 200_000),
    ("claude", 200_000),
    # GPT-6 / GPT-5.x / OpenAI family (aligned with Hermes DEFAULT_CONTEXT_LENGTHS)
    ("gpt-6.3-astra", 1_050_000),
    ("gpt-6.2-astra", 1_050_000),
    ("gpt-6-astra", 1_050_000),
    ("gpt-6.2-sol", 1_050_000),
    ("gpt-6.1-sol", 1_050_000),
    ("gpt-6-sol", 1_050_000),
    ("gpt-6.1-terra", 1_050_000),
    ("gpt-6-luna", 1_050_000),
    ("gpt-6", 1_050_000),
    ("gpt-5.6", 1_050_000),
    ("gpt-5.5", 1_050_000),
    ("gpt-5.4", 1_050_000),
    ("gpt-5", 400_000),
    ("gpt-4.1", 1_047_576),
    ("gpt-4o", 128_000),
    ("gpt-4", 128_000),
    ("o4-mini", 200_000),
    ("o3", 200_000),
    ("o1", 200_000),
    # DeepSeek / Grok / Kimi / GLM / MiniMax / Qwen / ERNIE
    ("deepseek-v4", 1_000_000),
    ("deepseek-chat", 1_000_000),
    ("deepseek-reasoner", 1_000_000),
    ("deepseek-flash", 1_000_000),
    ("deepseek", 128_000),
    ("grok-4.20", 1_000_000),
    ("grok-4.7", 256_000),
    ("grok-4.6", 256_000),
    ("grok-4", 256_000),
    ("kimi-k3", 256_000),
    ("kimi-k2", 256_000),
    ("glm-5", 200_000),
    ("glm-4", 128_000),
    ("minimax-m4", 200_000),
    ("minimax-m3", 200_000),
    ("minimax-m2", 200_000),
    ("qwen3", 131_072),
    ("ernie-5", 128_000),
    ("ernie", 128_000),
), key=lambda kv: len(kv[0]), reverse=True))

_EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh)$", re.IGNORECASE)


def infer_model_context_window(model: str | None, *, fallback: int = DEFAULT_WINDOW) -> tuple[int, str]:
    """Infer context window size for a model id when the harness does not report one."""
    raw = str(model or "").strip().lower()
    if not raw:
        return fallback, "default"
    if "[1m]" in raw:
        return ONE_M_WINDOW, "model-1m"
    # Strip optional provider prefix (e.g. "google/gemini-4-neon", "openai/gpt-6-astra").
    slug = raw.rsplit("/", 1)[-1]
    normalized = slug.replace("_", "-").replace(" ", "-")
    for key, window in _MODEL_CONTEXT_WINDOWS:
        if key in normalized:
            return window, "model-inferred"
    return fallback, "default"


# ---------------------------------------------------------- Antigravity (AGY)

def _agy_wanted(line: bytes) -> bool:
    return b'"PLANNER_RESPONSE"' in line and b'"input_tokens"' in line


def _agy_fold(facts: dict, record: dict) -> None:
    if record.get("type") != "PLANNER_RESPONSE":
        return
    inp = int(record.get("input_tokens") or 0)
    cache_read = int(record.get("cache_read_tokens") or 0)
    cache_create = int(record.get("cache_creation_tokens") or record.get("cache_creation_input_tokens") or 0)
    used = inp + cache_read + cache_create
    model = str(record.get("model") or "").strip()
    if used <= 0 and not model:
        return
    if model:
        facts["apiModel"] = model
    if used > 0:
        facts["used"] = used
        facts["updatedAt"] = record.get("created_at") or record.get("timestamp")


def agy_status(jsonl_path: str | None) -> dict | None:
    """Status line for an AGY transcript.jsonl (fallback when native pane lacks statusLine)."""
    if not jsonl_path:
        return None
    facts = _scan("agy", jsonl_path, _agy_wanted, _agy_fold)
    if not facts or ("used" not in facts and not facts.get("apiModel")):
        return None
    api_model = str(facts.get("apiModel") or "").strip()
    effort = ""
    shown_model = api_model
    match = _EFFORT_SUFFIX_RE.search(api_model)
    if match:
        effort = match.group(1).lower()
        shown_model = api_model[:match.start()]
    status: dict = {}
    if shown_model:
        status["model"] = shown_model
    if api_model:
        status["apiModel"] = api_model
    if effort:
        status["effort"] = effort
    if "used" in facts:
        window, source = infer_model_context_window(api_model)
        status.update({
            "contextTokens": facts["used"],
            "contextWindow": window,
            "contextPercent": _clamp_percent(facts["used"], window),
            "windowSource": source,
            "updatedAt": facts.get("updatedAt"),
        })
    return status or None

