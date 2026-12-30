"""Incremental summarizer — extracts key facts from JSONL conversation chunks without LLM."""

import json
import os
import re
from datetime import datetime, timezone

_SUMMARIES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "persist", "summaries")

_FILE_PATH_RE = re.compile(r"(?:/[\w./-]+\.[\w]+)")
_ERROR_RE = re.compile(r"(?:Error|Exception|error|failed|FAILED|错误|失败)[:\s](.{10,80})")


def _extract_facts_from_message(msg: dict) -> list[str]:
    facts = []
    content = msg.get("message", {}).get("content", "")

    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = " ".join(
            block.get("text", "") for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                name = block.get("name", "")
                inp = block.get("input", {})
                if name in ("Read", "Edit", "Write") and inp.get("file_path"):
                    facts.append(f"touched: {inp['file_path']}")
    else:
        text = ""

    for path in _FILE_PATH_RE.findall(text)[:5]:
        facts.append(f"referenced: {path}")

    for err in _ERROR_RE.findall(text)[:3]:
        facts.append(f"error: {err.strip()}")

    return facts


def summarize_jsonl(jsonl_path: str, session_id: str, since_uuid: str | None = None) -> dict | None:
    """Summarize new messages in a JSONL file since the last processed UUID."""
    if not os.path.isfile(jsonl_path):
        return None

    messages = []
    found_start = since_uuid is None
    first_uuid = None
    last_uuid = None

    with open(jsonl_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue

            uuid = msg.get("uuid", "")
            if not found_start:
                if uuid == since_uuid:
                    found_start = True
                continue

            if not first_uuid:
                first_uuid = uuid
            last_uuid = uuid
            messages.append(msg)

    if not messages:
        return None

    all_facts = []
    user_tasks = []

    for msg in messages:
        facts = _extract_facts_from_message(msg)
        all_facts.extend(facts)

        if msg.get("type") == "user":
            content = msg.get("message", {}).get("content", "")
            if isinstance(content, str) and len(content) > 10 and len(content) < 200:
                user_tasks.append(content[:100])

    # Deduplicate facts
    seen = set()
    unique_facts = []
    for f in all_facts:
        if f not in seen:
            seen.add(f)
            unique_facts.append(f)

    summary_text = ""
    if user_tasks:
        summary_text += "Tasks: " + "; ".join(user_tasks[-5:]) + "\n"
    if unique_facts:
        summary_text += "Facts: " + "; ".join(unique_facts[-15:])

    entry = {
        "chunk_start_uuid": first_uuid,
        "chunk_end_uuid": last_uuid,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "message_count": len(messages),
        "summary_text": summary_text.strip(),
        "key_facts": unique_facts[-15:],
    }

    os.makedirs(_SUMMARIES_DIR, exist_ok=True)
    summary_file = os.path.join(_SUMMARIES_DIR, f"{session_id}.jsonl")
    with open(summary_file, "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    return entry


def get_rolling_summary(session_id: str, max_entries: int = 10) -> str:
    """Get the rolling summary as markdown."""
    summary_file = os.path.join(_SUMMARIES_DIR, f"{session_id}.jsonl")
    if not os.path.isfile(summary_file):
        return ""

    entries = []
    with open(summary_file) as f:
        for line in f:
            if line.strip():
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

    entries = entries[-max_entries:]
    if not entries:
        return ""

    parts = ["# Rolling Summary\n"]
    for e in entries:
        parts.append(f"**{e.get('timestamp', '?')[:16]}** ({e.get('message_count', 0)} msgs)")
        if e.get("summary_text"):
            parts.append(e["summary_text"])
        parts.append("")

    return "\n".join(parts)
