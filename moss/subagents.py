"""Read-only view of the subagents a Claude Code session spawned.

Claude Code writes each subagent's transcript next to the parent session::

    <projects>/<slug>/<sid>/subagents/agent-<agentId>.jsonl
    <projects>/<slug>/<sid>/subagents/agent-<agentId>.meta.json   {agentType, description, toolUseId, spawnDepth}

Completion comes from the parent transcript: a ``queue-operation`` record whose
content is a ``<task-notification>`` with ``<task-id>`` (= agentId) and
``<status>``. An agent that is resumed notifies again, so the last one wins.

After a ``continued-in`` the new session directory holds symlinks to the old
one's subagent files; their records still name the old session id, so a
subagent belongs to the directory it is listed in, not to the id inside it.

Nothing here writes to Claude's files.
"""

from __future__ import annotations

import json
import os
import re
import time

from .session_status import _scan, claude_status

AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RUNNING_WINDOW_SECONDS = 600
_TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")
_STATUS_RE = re.compile(r"<status>([^<]+)</status>")


def subagents_dir(parent_jsonl: str) -> str:
    return os.path.join(os.path.splitext(parent_jsonl)[0], "subagents")


def _within(path: str, root: str) -> bool:
    real, base = os.path.realpath(path), os.path.realpath(root)
    return real == base or real.startswith(base + os.sep)


def subagent_jsonl(parent_jsonl: str, agent_id: str) -> str | None:
    """Transcript of one subagent, or None for an unknown or unsafe id.

    Symlinks are followed only while the target stays inside the same projects
    root (the parent's grandparent), which is where continuation links point.
    """
    if not parent_jsonl or not AGENT_ID_RE.match(agent_id or ""):
        return None
    path = os.path.join(subagents_dir(parent_jsonl), f"agent-{agent_id}.jsonl")
    projects_root = os.path.dirname(os.path.dirname(os.path.abspath(parent_jsonl)))
    if not os.path.isfile(path) or not _within(path, projects_root):
        return None
    return path


def _notification_wanted(line: bytes) -> bool:
    return b'"queue-operation"' in line and b"task-notification" in line


def _notification_fold(facts: dict, record: dict) -> None:
    if record.get("type") != "queue-operation" or record.get("operation") != "enqueue":
        return
    content = record.get("content")
    if not isinstance(content, str):
        return
    task = _TASK_ID_RE.search(content)
    status = _STATUS_RE.search(content)
    if task and status:
        facts[task.group(1).strip()] = {"status": status.group(1).strip(), "at": record.get("timestamp")}


def _completions(parent_jsonl: str) -> dict:
    return _scan("subagent-notes", parent_jsonl, _notification_wanted, _notification_fold) or {}


def _read_meta(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _first_timestamp(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            for _ in range(20):
                line = f.readline()
                if not line:
                    break
                try:
                    ts = json.loads(line).get("timestamp")
                except (ValueError, AttributeError):
                    continue
                if ts:
                    return ts
    except OSError:
        pass
    return None


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _subagent_tail_settled(path: str) -> bool:
    """True when a subagent transcript clearly ended in a plain reply or user interrupt."""
    try:
        size = os.path.getsize(path)
        if size <= 0:
            return False
        tail_bytes = min(size, 16384)
        with open(path, "rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
                f.readline()
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return False

    for raw in reversed(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        rtype = str(rec.get("type") or "")
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        content = msg.get("content") if "content" in msg else rec.get("content")
        if rtype == "user":
            if isinstance(content, str) and "[Request interrupted" in content:
                return True
            if isinstance(content, list) and any(
                isinstance(it, dict) and "[Request interrupted" in str(it.get("text") or it.get("content") or "")
                for it in content
            ):
                return True
            return False
        if rtype == "assistant":
            if isinstance(content, list):
                has_tool_use = any(isinstance(it, dict) and it.get("type") == "tool_use" for it in content)
                has_text = any(isinstance(it, dict) and it.get("type") == "text" and str(it.get("text") or "").strip() for it in content)
                return has_text and not has_tool_use
            if isinstance(content, str) and content.strip():
                return True
            return False
    return False


def list_subagents(parent_jsonl: str | None, pid: int = 0, now: float | None = None, *, alive: bool = True) -> list[dict]:
    """Subagents of a Claude session, newest activity first; [] when there are none."""
    if not parent_jsonl:
        return []
    directory = subagents_dir(parent_jsonl)
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    now = time.time() if now is None else now
    notes = _completions(parent_jsonl)
    parent_line = claude_status(parent_jsonl, pid) or {}
    rows = []
    for name in names:
        if not (name.startswith("agent-") and name.endswith(".jsonl")):
            continue
        agent_id = name[len("agent-"):-len(".jsonl")]
        path = subagent_jsonl(parent_jsonl, agent_id)
        if not path:
            continue
        try:
            mtime = os.path.getmtime(path)
            size = os.path.getsize(path)
        except OSError:
            continue
        meta = _read_meta(os.path.join(directory, f"agent-{agent_id}.meta.json"))
        note = notes.get(agent_id)
        if note:
            status = note["status"]
        elif not alive or (now - mtime) >= RUNNING_WINDOW_SECONDS:
            status = "stopped"
        elif (now - mtime) >= 30 and _subagent_tail_settled(path):
            status = "stopped"
        else:
            status = "running"
        row = {
            "agentId": agent_id,
            "description": str(meta.get("description") or agent_id),
            "agentType": str(meta.get("agentType") or ""),
            "spawnDepth": int(meta.get("spawnDepth") or 1),
            "toolUseId": meta.get("toolUseId"),
            "status": status,
            "startedAt": _first_timestamp(path),
            "updatedAt": _iso(mtime),
            "messageCount": max(1, size // 2048),
        }
        # A subagent on the parent's API model shares its window; any other model
        # gets no [1m] hint and falls back to Claude's default window.
        line = claude_status(path, pid, sidechain=True, main_model="")
        if line and parent_line.get("model") and line.get("apiModel") == parent_line.get("apiModel"):
            line = claude_status(path, pid, sidechain=True, main_model=parent_line["model"])
        if line:
            row["statusLine"] = line
        rows.append(row)
    rows.sort(key=lambda r: r["updatedAt"], reverse=True)
    return rows


def subagent_history(parent_jsonl: str | None, agent_id: str, limit: int = 200, offset: int = 0) -> dict | None:
    """Messages of one subagent in the same shape as session history, or None if unknown."""
    path = subagent_jsonl(parent_jsonl or "", agent_id)
    if not path:
        return None
    from .sessions.claude_history import _parse_history_full

    messages = _parse_history_full(path)
    total = len(messages)
    end = max(0, total - offset)
    start = max(0, end - limit) if limit > 0 else 0
    return {"messages": messages[start:end], "hasMore": start > 0, "total": total}

