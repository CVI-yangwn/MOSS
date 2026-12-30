"""Shared helpers: fork-history waits, session mapping, Codex/Grok pane cleanup."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time

from ..base import AgentCapabilities, AgentSession


_GROK_TIME_RE = re.compile(r"\s+\d{1,2}:\d{2}\s*(?:AM|PM)?\s*$", re.I)
_GROK_WORKED_RE = re.compile(r"^Worked for\s+\S+", re.I)
_CODEX_MODEL_FOOTER_RE = re.compile(r"^\s*(?:gpt|o\d|claude|gemini|deepseek)[\w.-]*\s+.+\s+~/", re.I)


def _wait_for_fork_history(resolve, delays: tuple[float, ...] = (0.0, 0.25, 0.5, 1.0, 1.5)):
    """Bridge the short interval between a visible TUI and durable history."""
    for delay in delays:
        if delay:
            time.sleep(delay)
        value = resolve()
        if value:
            return value
    return None


def _codex_tmux_idle(tmux_name: str) -> bool:
    """Detect Codex's prompt versus an active TUI turn from its pane tail."""
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", tmux_name, "-p", "-S", "-30"],
            capture_output=True, text=True, timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    if result.returncode != 0:
        return False
    content = result.stdout or ""
    tail = "\n".join(line for line in content.splitlines() if line.strip())[-5000:]
    if re.search(r"(?:Working \(|Waiting for background terminal|esc to interrupt)", tail, re.I):
        return False
    return bool(re.search(r"^\s*[›>]\s+", tail, re.M))


def _session_from_raw(raw: dict, harness: str, capabilities: AgentCapabilities) -> AgentSession:
    session_id = raw.get("sessionId", "")
    tmux_session = raw.get("inTmux") or raw.get("tmuxSession")
    cwd = raw.get("cwd") or os.path.expanduser("~")
    status = raw.get("status") or ("running" if raw.get("alive") else "history_only")
    title = raw.get("cwdShort") or os.path.basename(cwd) or session_id[:8]
    return AgentSession(
        harness=harness,
        session_id=session_id,
        cwd=cwd,
        alive=bool(raw.get("alive")),
        status=status,
        title=title,
        tmux_session=tmux_session,
        owner_user_id=raw.get("ownerUserId"),
        owner_username=raw.get("ownerUsername"),
        last_activity=raw.get("lastActivity") or raw.get("startedAt"),
        message_count=int(raw.get("messageCount") or 0),
        capabilities=capabilities,
        raw=dict(raw),
    )


def _clean_codex_pane_history(text: str) -> str:
    """Convert Codex TUI pane text into readable Markdown-ish content."""
    cleaned: list[str] = []
    for raw_line in (text or "").splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            if cleaned and cleaned[-1]:
                cleaned.append("")
            continue
        if stripped.startswith(("╭", "╰", "─")):
            continue
        if stripped.startswith("│"):
            inner = stripped.strip("│").strip()
            if not inner or inner.startswith((">_ OpenAI Codex", "model:", "directory:", "permissions:", "Tip:")):
                continue
            line = inner
            stripped = line.strip()
        if stripped.startswith(("› ", "> ")):
            continue
        if stripped.startswith(("⠴ ", "⠦ ", "⠧ ", "⠇ ", "⠏ ", "⠋ ", "⠙ ", "⠹ ", "⠸ ", "⠼ ")):
            continue
        if stripped.startswith(("Welcome back!", "What's new", "Check the Claude Code changelog")):
            continue
        if stripped.startswith("Worked for "):
            continue
        if "esc to interrupt" in stripped or "shift+tab to cycle" in stripped or "Reconnecting..." in stripped:
            continue
        if _CODEX_MODEL_FOOTER_RE.match(stripped):
            continue
        if stripped.startswith("• "):
            line = re.sub(r"^(\s*)•\s+", r"\1- ", line)
        elif stripped.startswith("└ "):
            line = re.sub(r"^(\s*)└\s+", r"\1  - ", line)
        cleaned.append(line)
    while cleaned and not cleaned[0]:
        cleaned.pop(0)
    while cleaned and not cleaned[-1]:
        cleaned.pop()
    return "\n".join(cleaned).strip()


def _grok_clean_pane_line(line: str) -> str:
    line = line.replace("\u00a0", " ").strip()
    if not line:
        return ""
    # Grok TUI often renders messages inside box borders. Remove edge glyphs but
    # keep the text inside the line for transcript parsing.
    line = line.strip(" │█")
    line = _GROK_TIME_RE.sub("", line).strip()
    return line


def _grok_is_ui_line(line: str) -> bool:
    if not line:
        return True
    if re.match(r"^[\u2800-\u28ff]\s*", line) and ("Waiting for response" in line or "[stop]" in line):
        return True
    if "Waiting for response" in line and "[stop]" in line:
        return True
    if any(ch in line for ch in "╭╮╰╯┌┐└┘─"):
        return True
    if "Shift+Tab:" in line or "Ctrl+x:" in line or "Ctrl+e:" in line or "Space:prompt" in line:
        return True
    if _GROK_WORKED_RE.match(line):
        return True
    if line.startswith("root@") or " bash '" in line:
        return True
    if " / 500K" in line and "paddlejob" in line:
        return True
    return False


def _parse_grok_pane_history(text: str, limit: int = 200, offset: int = 0, session_key: str = "") -> list[dict]:
    messages: list[dict] = []
    assistant_lines: list[str] = []

    def flush_assistant() -> None:
        nonlocal assistant_lines
        content = "\n".join(assistant_lines).strip()
        assistant_lines = []
        if not content:
            return
        digest = hashlib.md5(f"grok:{session_key}:{len(messages)}:assistant:{content}".encode()).hexdigest()
        messages.append({"role": "assistant", "content": content, "timestamp": None, "uuid": f"pane:{digest}"})

    for raw_line in text.splitlines():
        line = _grok_clean_pane_line(raw_line)
        if _grok_is_ui_line(line):
            continue

        if "❯" in line:
            prompt = line.split("❯", 1)[1].strip()
            prompt = _GROK_TIME_RE.sub("", prompt).strip(" │█")
            if not prompt or prompt == "Build anything":
                continue
            flush_assistant()
            digest = hashlib.md5(f"grok:{session_key}:{len(messages)}:user:{prompt}".encode()).hexdigest()
            messages.append({"role": "user", "content": prompt, "timestamp": None, "uuid": f"pane:{digest}"})
            continue

        if messages and messages[-1].get("role") == "user":
            assistant_lines.append(line)
        elif assistant_lines:
            assistant_lines.append(line)

    flush_assistant()

    if offset:
        end = max(0, len(messages) - offset)
    else:
        end = len(messages)
    start = max(0, end - max(limit, 0)) if limit else 0
    return messages[start:end]
