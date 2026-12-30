"""MOSS as a generic harness converter.

Normalizes any supported harness's session jsonl into a common Conversation
model, then writes it back as a fork-able jsonl for a target harness. The
converted file is consumed by the target CLI's native fork path (Pi's
``--fork <file>``), so the new session truly continues the old conversation
instead of starting from a summary.

V1 codecs:
  extract: codex, pi, claude
  write:   pi

Additional writers are registered in :data:`WRITERS` as their CLIs are
validated (e.g. Codex's ``fork`` resolves sessions through its state DB, so a
bare rollout file is not enough yet).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

MAX_MESSAGES = 200
MAX_TEXT_CHARS = 16000
MAX_TOOL_CHARS = 2000


class ConversionError(Exception):
    """Raised when a session cannot be converted for cross-harness fork."""


@dataclass
class ConversationMessage:
    role: str  # "user" | "assistant"
    text: str
    timestamp: Optional[str] = None


@dataclass
class Conversation:
    session_id: str = ""
    cwd: str = ""
    created_at: Optional[str] = None
    system_instructions: str = ""
    messages: list[ConversationMessage] = field(default_factory=list)
    source_harness: str = ""
    source_path: str = ""

    @property
    def has_content(self) -> bool:
        return any(msg.text.strip() for msg in self.messages)


@dataclass
class ForkArtifact:
    """Result of writing a converted session for a target harness.

    ``path`` is the on-disk converted jsonl; ``fork_ref`` is the reference the
    target CLI consumes in its native fork path (a jsonl path for Pi, a session
    id for Codex/Claude once registered in their session stores).
    """

    path: str
    fork_ref: str


def _truncate(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[truncated]"


def _content_to_text(content) -> str:
    """Flatten message content (str or block list) into plain text."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = str(block.get("type") or "")
        if block_type in ("text", "input_text", "output_text"):
            text = str(block.get("text") or "")
            if text:
                parts.append(text)
        elif block_type in ("reasoning", "reasoning_text"):
            # Reasoning is context noise for the target harness; skip it.
            continue
        elif block_type in ("tool_call", "tool_use", "function_call"):
            name = str(block.get("name") or block.get("function") or "")
            args = block.get("arguments") or block.get("input") or ""
            parts.append(f"[工具调用] {name}: {_truncate(str(args), MAX_TOOL_CHARS)}")
        elif block_type in ("tool_result", "tool_output", "function_call_output"):
            parts.append(f"[工具输出] {_truncate(str(block.get('content') or block.get('output') or ''), MAX_TOOL_CHARS)}")
    return "\n".join(part for part in parts if part)


def _append_tool_text(messages: list[ConversationMessage], text: str) -> None:
    """Attach tool activity to the assistant message that triggered it."""
    if not messages:
        return
    messages[-1].text = (messages[-1].text.rstrip() + "\n\n" + text).strip()


# ---------------------------------------------------------------------------
# Extractors: harness session jsonl -> Conversation
# ---------------------------------------------------------------------------

def _extract_codex(path: str) -> Conversation:
    conv = Conversation(source_harness="codex", source_path=path)
    messages: list[ConversationMessage] = []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            try:
                entry = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            etype = entry.get("type")
            if etype == "session_meta":
                payload = entry.get("payload") or {}
                conv.session_id = str(payload.get("session_id") or payload.get("id") or "")
                conv.cwd = str(payload.get("cwd") or "")
                conv.created_at = str(payload.get("timestamp") or "")
                base = payload.get("base_instructions") or {}
                if isinstance(base, dict):
                    conv.system_instructions = str(base.get("text") or "")
            elif etype == "response_item":
                payload = entry.get("payload") or {}
                ptype = payload.get("type")
                if ptype == "message":
                    role = str(payload.get("role") or "")
                    if role not in ("user", "assistant"):
                        continue
                    text = _truncate(_content_to_text(payload.get("content")))
                    if not text:
                        continue
                    messages.append(ConversationMessage(role, text, str(entry.get("timestamp") or "")))
                elif ptype in ("custom_tool_call", "function_call"):
                    name = str(payload.get("name") or "")
                    args = payload.get("input") or payload.get("arguments") or ""
                    _append_tool_text(
                        messages,
                        f"[工具调用] {name}: {_truncate(str(args), MAX_TOOL_CHARS)}",
                    )
                elif ptype in ("custom_tool_call_output", "function_call_output"):
                    _append_tool_text(
                        messages,
                        f"[工具输出] {_truncate(str(payload.get('output') or payload.get('content') or ''), MAX_TOOL_CHARS)}",
                    )
    conv.messages = messages[-MAX_MESSAGES:]
    return conv


def _extract_pi(path: str) -> Conversation:
    conv = Conversation(source_harness="pi", source_path=path)
    messages: list[ConversationMessage] = []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            try:
                entry = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            etype = entry.get("type")
            if etype == "session":
                conv.session_id = str(entry.get("id") or "")
                conv.cwd = str(entry.get("cwd") or "")
                conv.created_at = str(entry.get("timestamp") or "")
            elif etype == "message":
                msg = entry.get("message") or {}
                role = str(msg.get("role") or "")
                if role not in ("user", "assistant"):
                    continue
                text = _truncate(_content_to_text(msg.get("content")))
                if not text:
                    continue
                messages.append(ConversationMessage(role, text, str(entry.get("timestamp") or "")))
    conv.messages = messages[-MAX_MESSAGES:]
    return conv


def _extract_claude(path: str) -> Conversation:
    conv = Conversation(source_harness="claude", source_path=path)
    messages: list[ConversationMessage] = []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            try:
                entry = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue
            etype = entry.get("type")
            if etype == "summary":
                payload = entry.get("summary") or entry.get("message") or {}
                if isinstance(payload, dict):
                    conv.system_instructions = str(payload.get("content") or "")[:MAX_TEXT_CHARS]
                continue
            msg = entry.get("message") or {}
            role = str(msg.get("role") or etype or "")
            if role not in ("user", "assistant"):
                continue
            text = _truncate(_content_to_text(msg.get("content")))
            if not text:
                continue
            messages.append(ConversationMessage(role, text, str(entry.get("timestamp") or "")))
    conv.messages = messages[-MAX_MESSAGES:]
    return conv


def _extract_agy(path: str) -> Conversation:
    import re
    from ..agent_bridge.agy import _record_messages

    match = re.search(r"/brain/([0-9a-fA-F-]{36})/", path)
    sid = match.group(1) if match else ""
    conv = Conversation(source_harness="agy", source_path=path, session_id=sid)
    raw_msgs = _record_messages(path, sid) if sid else _record_messages(path, "00000000-0000-4000-8000-000000000000")
    messages: list[ConversationMessage] = []
    for item in raw_msgs:
        role = str(item.get("role") or "")
        if role not in ("user", "assistant") or item.get("isToolOutput"):
            continue
        content = item.get("content")
        if not (isinstance(content, str) and content.strip()):
            parts = item.get("parts") or []
            content = "\n".join(
                str(p.get("text") or "").strip()
                for p in parts
                if isinstance(p, dict) and p.get("type") == "text"
            )
        text = _truncate(str(content or "").strip())
        if not text:
            continue
        messages.append(ConversationMessage(role, text, str(item.get("timestamp") or "")))
    conv.messages = messages[-MAX_MESSAGES:]
    return conv


def _extract_hermes(path: str, session_id: str = "") -> Conversation:
    from ..agent_bridge.hermes import _record_messages

    sid = (session_id or "").strip()
    if "#" in path and not sid:
        path, sid = path.split("#", 1)
    conv = Conversation(source_harness="hermes", source_path=path, session_id=sid)
    if not sid:
        return conv
    raw_msgs = _record_messages(path, sid)
    messages: list[ConversationMessage] = []
    for item in raw_msgs:
        role = str(item.get("role") or "")
        if role not in ("user", "assistant") or item.get("isToolOutput"):
            continue
        content = item.get("content")
        if not (isinstance(content, str) and content.strip()):
            parts = item.get("parts") or []
            content = "\n".join(
                str(p.get("text") or "").strip()
                for p in parts
                if isinstance(p, dict) and p.get("type") == "text"
            )
        text = _truncate(str(content or "").strip())
        if not text:
            continue
        messages.append(ConversationMessage(role, text, str(item.get("timestamp") or "")))
    conv.messages = messages[-MAX_MESSAGES:]
    return conv


EXTRACTORS: dict[str, Callable[..., Conversation]] = {
    "codex": _extract_codex,
    "pi": _extract_pi,
    "claude": _extract_claude,
    "agy": _extract_agy,
    "hermes": _extract_hermes,
}


def extract_conversation(harness: str, path: str, session_id: str = "") -> Conversation:
    harness = (harness or "").lower()
    extractor = EXTRACTORS.get(harness)
    if extractor is None:
        raise ConversionError(f"cross-harness fork from {harness or 'unknown'} is not supported yet")
    real_path = path.split("#", 1)[0] if harness == "hermes" and "#" in path else path
    if not real_path or not os.path.isfile(real_path):
        raise ConversionError("source session history file is missing")
    try:
        if harness == "hermes":
            return extractor(path, session_id)
        return extractor(path)
    except OSError as exc:
        raise ConversionError(f"failed to read {harness} history: {exc}") from exc


# ---------------------------------------------------------------------------
# Writers: Conversation -> target harness fork-able jsonl
# ---------------------------------------------------------------------------

def _pi_message(role: str, text: str, timestamp: str, *, model: Optional[str] = None, provider: Optional[str] = None) -> dict:
    msg: dict = {
        "role": role,
        "content": [{"type": "text", "text": text}],
    }
    if role == "assistant":
        # Pi's TUI footer sums usage totals over assistant messages and reads
        # usage.input/cost.total unguarded; converted history has no real
        # usage, so supply zeroed counters in Pi's expected shape.
        msg["provider"] = provider or ""
        msg["model"] = model or ""
        msg["responseModel"] = model or ""
        msg["usage"] = {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "reasoning": 0,
            "totalTokens": 0,
            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "total": 0},
        }
    return {
        "type": "message",
        "id": uuid.uuid4().hex[:8],
        "parentId": None,
        "timestamp": timestamp,
        "message": msg,
    }


def _write_pi(conv: Conversation, target_cwd: str, target_home: str, model: Optional[str] = None, provider: Optional[str] = None) -> ForkArtifact:
    """Write a Pi fork-able jsonl (session header + converted message lines).

    Pi's SessionManager.forkFrom only requires a ``session`` header; every
    other line is copied verbatim into the new rollout.
    """
    session_dir = os.path.join(target_home, "sessions")
    os.makedirs(session_dir, exist_ok=True)
    sid = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    ts = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    fname = now.strftime("%Y-%m-%dT%H-%M-%S") + f"-{now.microsecond // 1000:03d}Z_{sid}.jsonl"
    path = os.path.join(session_dir, fname)

    lines: list[str] = [
        json.dumps(
            {
                "type": "session",
                "version": 3,
                "id": sid,
                "timestamp": ts,
                "cwd": target_cwd,
                "parentSession": conv.source_path,
            },
            ensure_ascii=False,
        )
    ]
    if model:
        lines.append(
            json.dumps(
                {
                    "type": "model_change",
                    "id": uuid.uuid4().hex[:8],
                    "parentId": None,
                    "timestamp": ts,
                    "provider": provider or "",
                    "modelId": model,
                },
                ensure_ascii=False,
            )
        )
    if conv.system_instructions.strip():
        lines.append(
            json.dumps(
                _pi_message(
                    "user",
                    "【从原会话继承的系统指令，请继续遵守】\n\n" + _truncate(conv.system_instructions),
                    conv.created_at or ts,
                ),
                ensure_ascii=False,
            )
        )
    for msg in conv.messages:
        lines.append(json.dumps(_pi_message(msg.role, msg.text, msg.timestamp or ts, model=model, provider=provider), ensure_ascii=False))

    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return ForkArtifact(path=path, fork_ref=path)


def _cli_version_from_state_db(state_db: str) -> str:
    if not state_db or not os.path.isfile(state_db):
        return ""
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{state_db}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute(
                "select cli_version from threads where cli_version is not null and cli_version != '' order by updated_at desc limit 1"
            ).fetchone()
            return str(row[0]) if row and row[0] else ""
        finally:
            con.close()
    except Exception:
        return ""


def _other_codex_state_dbs(exclude: str) -> list[str]:
    """Other codex state DBs on this host (global home + per-owner homes)."""
    excluded = os.path.realpath(exclude) if exclude else ""
    candidates = [os.path.expanduser("~/.codex/state_5.sqlite")]
    try:
        from ..agent_secrets import AGENT_HOMES_DIR

        for owner in sorted(os.listdir(AGENT_HOMES_DIR)):
            candidates.append(os.path.join(AGENT_HOMES_DIR, owner, "codex", "state_5.sqlite"))
    except Exception:
        pass
    return [path for path in candidates if os.path.realpath(path) != excluded]


def _codex_binary() -> str:
    """Resolve the codex CLI including MOSS's private tool dirs.

    A bare ``shutil.which('codex')`` fails inside the server process, whose PATH
    does not carry the bootstrap npm-global/bin.
    """
    try:
        from ..sessions.tooling import _which_tool

        resolved = _which_tool("codex")
        if resolved:
            return resolved
    except Exception:
        pass
    return shutil.which("codex") or ""


def _codex_cli_version(state_db: str) -> str:
    """Return the CLI version codex records for its own threads, so a converted
    thread is resolvable by ``codex fork <sid>`` (codex filters fork candidates
    by cli_version).

    Lookup order: the target home's DB, then any other codex state DB on this
    host (one codex binary serves all homes, so the version matches), then
    ``codex --version``. An empty cli_version yields a thread the CLI silently
    refuses to fork, so the extra lookups matter on hosts where codex is not on
    the server process' PATH.
    """
    version = _cli_version_from_state_db(state_db)
    if version:
        return version

    for candidate in _other_codex_state_dbs(state_db):
        version = _cli_version_from_state_db(candidate)
        if version:
            return version

    binary = _codex_binary()
    if not binary:
        return ""
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5)
        raw = (out.stdout or out.stderr or "").strip()
        m = re.search(r"codex-cli\s+([\w.+-]+)", raw)
        return m.group(1) if m else raw.splitlines()[0] if raw else ""
    except Exception:
        return ""


def _register_codex_thread(state_db: str, sid: str, rollout_path: str, cwd: str, model: Optional[str], provider: Optional[str], first_user_text: str) -> None:
    """Index a converted rollout in Codex's ``threads`` state table so that
    ``codex fork <sid>`` can resolve it by id."""
    import sqlite3
    import time as _time

    if not state_db or not os.path.isfile(state_db):
        raise ConversionError(f"Codex state DB not found at {state_db}")
    now = int(_time.time())
    now_ms = int(_time.time() * 1000)
    summary = _truncate(first_user_text, 1000)
    cli_version = _codex_cli_version(state_db)
    try:
        con = sqlite3.connect(state_db, timeout=10)
        con.execute(
            """
            INSERT OR REPLACE INTO threads (
                id, rollout_path, created_at, updated_at, source, model_provider,
                cwd, title, sandbox_policy, approval_mode, cli_version,
                first_user_message, memory_mode, model, reasoning_effort,
                created_at_ms, updated_at_ms, thread_source, preview,
                recency_at, recency_at_ms, history_mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid, rollout_path, now, now, "cli", provider or "ebill",
                cwd, summary, '{"type":"disabled"}', "never", cli_version,
                summary, "enabled", model, None,
                now_ms, now_ms, "user", summary,
                now, now_ms, "legacy",
            ),
        )
        con.commit()
    except sqlite3.Error as exc:
        raise ConversionError(f"failed to index Codex fork thread: {exc}") from exc
    finally:
        try:
            con.close()
        except Exception:
            pass


def _write_codex(conv: Conversation, target_cwd: str, target_home: str, model: Optional[str] = None, provider: Optional[str] = None) -> ForkArtifact:
    """Write a Codex rollout and index it in the Codex state DB.

    Codex's ``fork`` resolves sessions by id through ``state_5.sqlite``, so a
    bare rollout file is not enough: we also insert the thread row (same layout
    as real rollouts: ``sessions/<YYYY>/<MM>/<DD>/rollout-<ts>-<sid>.jsonl``).
    """
    session_dir = os.path.join(target_home, "sessions")
    now = datetime.now(timezone.utc)
    rel = os.path.join(now.strftime("%Y"), now.strftime("%m"), now.strftime("%d"))
    os.makedirs(os.path.join(session_dir, rel), exist_ok=True)
    sid = str(uuid.uuid4())
    ts = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    fname = f"rollout-{now.strftime('%Y-%m-%dT%H-%M-%S')}-{sid}.jsonl"
    path = os.path.join(session_dir, rel, fname)
    cli_version = _codex_cli_version(os.path.join(target_home, "state_5.sqlite"))
    lines: list[str] = [
        json.dumps(
            {
                "timestamp": ts,
                "type": "session_meta",
                "payload": {
                    "session_id": sid,
                    "id": sid,
                    "timestamp": ts,
                    "cwd": target_cwd,
                    "originator": "codex-tui",
                    "cli_version": cli_version,
                    "source": "cli",
                    "thread_source": "user",
                    "model_provider": provider or "",
                    "base_instructions": {"text": conv.system_instructions},
                },
            },
            ensure_ascii=False,
        )
    ]
    for msg in conv.messages:
        block_type = "input_text" if msg.role == "user" else "output_text"
        lines.append(
            json.dumps(
                {
                    "timestamp": msg.timestamp or ts,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": msg.role,
                        "content": [{"type": block_type, "text": msg.text}],
                    },
                },
                ensure_ascii=False,
            )
        )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    first_user = next((m.text for m in conv.messages if m.role == "user"), "")
    _register_codex_thread(
        os.path.join(target_home, "state_5.sqlite"),
        sid,
        path,
        target_cwd,
        model,
        provider,
        first_user,
    )
    return ForkArtifact(path=path, fork_ref=sid)


def _claude_project_dir(cwd: str) -> str:
    """Claude Code encodes the cwd into project dir names: '/' and '_' -> '-'."""
    encoded = (cwd or "/").replace("/", "-").replace("_", "-")
    return encoded or "default"


def _write_claude(conv: Conversation, target_cwd: str, target_home: str, model: Optional[str] = None, provider: Optional[str] = None) -> ForkArtifact:
    """Write a Claude Code session jsonl under ``projects/<encoded-cwd>/``.

    Claude's ``--resume <sid> --fork-session`` path resolves sessions by the
    jsonl filename uuid, so the converted history only needs the mode header
    plus user/assistant lines with chained uuids.
    """

    sid = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    ts = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    proj_dir = os.path.join(target_home, "projects", _claude_project_dir(target_cwd))
    os.makedirs(proj_dir, exist_ok=True)
    path = os.path.join(proj_dir, f"{sid}.jsonl")

    try:
        branch = subprocess.run(
            ["git", "-C", target_cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=3,
        ).stdout.strip()
    except Exception:
        branch = "master"

    lines: list[dict] = [{"type": "mode", "mode": "default", "sessionId": sid}]
    prev_uuid: Optional[str] = None

    def base_fields(role: str) -> dict:
        fields = {
            "parentUuid": prev_uuid,
            "isSidechain": False,
            "type": role,
            "uuid": str(uuid.uuid4()),
            "timestamp": ts,
            "cwd": target_cwd,
            "sessionId": sid,
            "entrypoint": "cli",
            "gitBranch": branch,
        }
        if role == "user":
            fields["permissionMode"] = "dontAsk"
            fields["origin"] = {"kind": "human"}
            fields["promptSource"] = "typed"
            fields["userType"] = "external"
            fields["version"] = "2.1.210"
        return fields

    if conv.system_instructions.strip():
        lines.append(
            {
                **base_fields("user"),
                "message": {
                    "role": "user",
                    "content": "【从原会话继承的系统指令，请继续遵守】\n\n" + _truncate(conv.system_instructions),
                },
            }
        )
    for msg in conv.messages:
        if msg.role not in ("user", "assistant"):
            continue
        entry = base_fields(msg.role)
        if msg.role == "user":
            entry["message"] = {"role": "user", "content": msg.text}
        else:
            assistant_msg = {"role": "assistant", "content": [{"type": "text", "text": msg.text}]}
            if model:
                assistant_msg["model"] = model
            entry["message"] = assistant_msg
        lines.append(entry)
        prev_uuid = entry["uuid"]

    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n")
    return ForkArtifact(path=path, fork_ref=sid)


WRITERS: dict[str, Callable[..., ForkArtifact]] = {
    "pi": _write_pi,
    "codex": _write_codex,
    "claude": _write_claude,
}


def write_fork_jsonl(
    target_harness: str,
    conv: Conversation,
    target_cwd: str,
    target_home: str,
    *,
    model: Optional[str] = None,
    provider: Optional[str] = None,
) -> ForkArtifact:
    target_harness = (target_harness or "").lower()
    writer = WRITERS.get(target_harness)
    if writer is None:
        raise ConversionError(f"cross-harness fork to {target_harness or 'unknown'} is not supported yet")
    return writer(conv, target_cwd, target_home, model=model, provider=provider)


def can_fork_to(target_harness: str) -> bool:
    return (target_harness or "").lower() in WRITERS
