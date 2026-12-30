"""Hook engine — enforcement layer for agent tool calls."""

import json
import os
import re
import uuid
from collections import deque
from datetime import datetime, timezone

_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "persist", "hooks")
_RULES_FILE = os.path.join(_DATA_DIR, "enforcement_rules.jsonl")
_AUDIT_FILE = os.path.join(_DATA_DIR, "audit.jsonl")

_SEED_RULES = [
    {"pattern": r"rm\s+(-[rf]+\s+)*(/root|/data|gpfs|/home)", "pattern_type": "regex", "tool": "Bash", "action": "block", "message": "Destructive rm on important path. Use a safer alternative."},
    {"pattern": r"git\s+push\s+--force.*\b(main|master)\b", "pattern_type": "regex", "tool": "Bash", "action": "block", "message": "Force push to main/master is blocked."},
    {"pattern": r"kill\s+(-9\s+)?(watchdog|moss)", "pattern_type": "regex", "tool": "Bash", "action": "warn", "message": "Killing infrastructure processes — are you sure?"},
    {"pattern": r"pip\s+install\s+(?!.*--target)(?!.*-t\s)", "pattern_type": "regex", "tool": "Bash", "action": "warn", "message": "pip install without --target or venv. Use explicit env."},
    {"pattern": r">\s*/dev/null\s+2>&1", "pattern_type": "regex", "tool": "Bash", "action": "audit", "message": "Command hides all output — errors will be invisible."},
    {"pattern": r"^/etc/", "pattern_type": "regex", "tool": "Write", "action": "block", "message": "Writing to /etc/ is blocked."},
]


def _ensure_dir():
    os.makedirs(_DATA_DIR, exist_ok=True)


def _load_rules() -> list[dict]:
    if not os.path.isfile(_RULES_FILE):
        _seed_rules()
    rules = []
    with open(_RULES_FILE) as f:
        for line in f:
            if line.strip():
                try:
                    rules.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return [r for r in rules if r.get("active", True)]


def _seed_rules():
    _ensure_dir()
    with open(_RULES_FILE, "w") as f:
        for seed in _SEED_RULES:
            rule = {
                "id": str(uuid.uuid4()),
                **seed,
                "confidence": 0.9,
                "hits": 0,
                "false_positives": 0,
                "active": True,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            f.write(json.dumps(rule, ensure_ascii=False) + "\n")


def _rewrite_rules(rules: list[dict]):
    _ensure_dir()
    with open(_RULES_FILE, "w") as f:
        for r in rules:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _match_text(tool_name: str, tool_input: dict) -> str:
    if tool_name == "Bash":
        return tool_input.get("command", "")
    elif tool_name in ("Write", "Edit"):
        return tool_input.get("file_path", "")
    return json.dumps(tool_input)


def evaluate_pre(tool_name: str, tool_input: dict, session_id: str = "") -> dict:
    text = _match_text(tool_name, tool_input)
    rules = _load_rules()

    for rule in rules:
        if rule.get("tool") and rule["tool"] != tool_name:
            continue
        if rule.get("confidence", 0) < 0.3:
            continue

        pattern = rule.get("pattern", "")
        matched = False
        if rule.get("pattern_type") == "regex":
            try:
                matched = bool(re.search(pattern, text))
            except re.error:
                continue
        else:
            matched = pattern.lower() in text.lower()

        if matched:
            # Update hit count
            rule["hits"] = rule.get("hits", 0) + 1
            _rewrite_rules(rules)

            action = rule.get("action", "audit")
            result = {
                "decision": "block" if action == "block" else "allow",
                "rule_id": rule["id"],
                "action": action,
            }
            if rule.get("message"):
                if action == "block":
                    result["reason"] = rule["message"]
                else:
                    result["message"] = rule["message"]
            return result

    return {"decision": "allow"}


# --- Signal extraction state ---
_BUFFER_SIZE = 10
_session_buffers: dict[str, deque] = {}

_ERROR_PATTERNS = re.compile(
    r"(error|failed|fatal|exception|denied|not found|no space|timeout|refused)",
    re.IGNORECASE,
)

_SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization:\s*bearer\s+)[^\s'\"]+"),
    re.compile(r"(?i)((?:api[_-]?key|token|secret|password)\s*[=:]\s*)[^\s'\"]+"),
    re.compile(r"(?i)((?:--api[_-]?key|--token|--password)\s+)[^\s'\"]+"),
)


def _redact_signal_text(value: str) -> str:
    """Remove common inline credential forms before persisting learned rules."""
    text = value
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(r"\1[REDACTED]", text)
    return text[:200]


def _extract_error_signature(tool_result: dict) -> str:
    """Extract a short error signature from a failed tool result."""
    stderr = tool_result.get("stderr", "")
    if stderr:
        # Take first meaningful line
        for line in stderr.strip().splitlines():
            line = line.strip()
            if line and _ERROR_PATTERNS.search(line):
                return line[:150]
        return stderr.strip().splitlines()[0][:150] if stderr.strip() else ""
    error = tool_result.get("error", "")
    if error:
        return str(error)[:150]
    return ""


def _try_extract_signal(session_id: str, current_entry: dict):
    """Check buffer for failure->success patterns."""
    buf = _session_buffers.get(session_id)
    if not buf:
        return

    # Pattern 1: success after failure of same tool type
    if current_entry["success"] and current_entry["tool"] == "Bash":
        for prev in reversed(buf):
            if prev is current_entry:
                continue
            if prev["tool"] == "Bash" and not prev["success"] and prev.get("error_sig"):
                # Found a failure followed by success
                error_sig = _redact_signal_text(prev["error_sig"])
                failed_cmd = _redact_signal_text(prev["input_summary"])
                success_cmd = _redact_signal_text(current_entry["input_summary"])
                if failed_cmd == success_cmd:
                    break  # exact same command, not a real fix
                try:
                    from . import rules as learned_rules
                    learned_rules.add_rule(
                        pattern=f"Bash command failed with: {error_sig}",
                        strategy=(
                            f"A later command succeeded in the same session. Failed command: `{failed_cmd}`. "
                            f"Successful command: `{success_cmd}`. Re-check environment-specific arguments before reuse."
                        ),
                        source="hook-engine/failure-success",
                        confidence=0.45,
                        tags=["auto-extracted", "failure-success", "bash"],
                        deduplicate=True,
                    )
                except Exception:
                    # Learning must never break the tool hook itself.
                    pass
                break


def record_post(tool_name: str, tool_input: dict, tool_result: dict, session_id: str = "") -> dict:
    _ensure_dir()
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "tool": tool_name,
        "input_summary": _match_text(tool_name, tool_input)[:200],
        "success": _is_success(tool_result),
        "session_id": session_id,
    }

    # Signal extraction: track in buffer
    if session_id:
        if session_id not in _session_buffers:
            _session_buffers[session_id] = deque(maxlen=_BUFFER_SIZE)
        buf_entry = dict(entry)
        if not entry["success"]:
            buf_entry["error_sig"] = _extract_error_signature(tool_result)
        _session_buffers[session_id].append(buf_entry)
        _try_extract_signal(session_id, buf_entry)

    with open(_AUDIT_FILE, "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return {"status": "recorded"}


def _is_success(tool_result: dict) -> bool:
    if "exit_code" in tool_result:
        return tool_result["exit_code"] == 0
    if "error" in tool_result:
        return False
    return True


def get_rules() -> list[dict]:
    return _load_rules()


def add_rule(rule_data: dict) -> dict:
    _ensure_dir()
    rule = {
        "id": str(uuid.uuid4()),
        "pattern": rule_data["pattern"],
        "pattern_type": rule_data.get("pattern_type", "regex"),
        "tool": rule_data.get("tool", ""),
        "action": rule_data.get("action", "warn"),
        "message": rule_data.get("message", ""),
        "confidence": rule_data.get("confidence", 0.7),
        "hits": 0,
        "false_positives": 0,
        "active": True,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    with open(_RULES_FILE, "a") as f:
        f.write(json.dumps(rule, ensure_ascii=False) + "\n")
    return rule


def update_rule(rule_id: str, updates: dict) -> dict | None:
    rules = _load_rules()
    # Also load inactive rules for update
    all_rules = []
    if os.path.isfile(_RULES_FILE):
        with open(_RULES_FILE) as f:
            for line in f:
                if line.strip():
                    try:
                        all_rules.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue

    for r in all_rules:
        if r["id"] == rule_id:
            for k, v in updates.items():
                if k != "id":
                    r[k] = v
            _rewrite_rules(all_rules)
            return r
    return None


def mark_false_positive(rule_id: str) -> dict | None:
    rules = []
    if os.path.isfile(_RULES_FILE):
        with open(_RULES_FILE) as f:
            for line in f:
                if line.strip():
                    try:
                        rules.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
    for r in rules:
        if r["id"] == rule_id:
            r["false_positives"] = r.get("false_positives", 0) + 1
            r["confidence"] = max(0.1, r.get("confidence", 0.9) - 0.1)
            _rewrite_rules(rules)
            return r
    return None


def get_stats() -> dict:
    rules = _load_rules()
    total_hits = sum(r.get("hits", 0) for r in rules)
    total_fp = sum(r.get("false_positives", 0) for r in rules)
    blocks = sum(1 for r in rules if r.get("action") == "block")
    warns = sum(1 for r in rules if r.get("action") == "warn")

    audit_count = 0
    if os.path.isfile(_AUDIT_FILE):
        with open(_AUDIT_FILE) as f:
            audit_count = sum(1 for _ in f)

    return {
        "rules_count": len(rules),
        "blocks_rules": blocks,
        "warn_rules": warns,
        "total_hits": total_hits,
        "total_false_positives": total_fp,
        "audit_entries": audit_count,
    }
