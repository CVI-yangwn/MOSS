"""Distiller — scans trajectory signals and proposes heuristic rules."""

import glob
import json
import os
import re
import time
import uuid

from .store import DATA_DIR, append_event, read_events
from ..services import rules as rules_svc

_PROJECTS_DIR = os.path.expanduser("~/.claude/projects")
_CORRECTION_RE = re.compile(
    r"(不是.*你[应要得]|不要.*了|别[用做搞弄加删改装写]|你[忘漏]了|怎么又|我[说讲]过了|"
    r"no[, ].*you should|wrong|stop doing|不对|重新[来做搞])",
    re.IGNORECASE,
)
_SCAN_STATE_FILE = os.path.join(DATA_DIR, ".scan_state.json")


def _load_scan_state() -> dict:
    try:
        with open(_SCAN_STATE_FILE) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _save_scan_state(state: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(_SCAN_STATE_FILE, "w") as f:
        json.dump(state, f)


def scan_jsonl_for_signals():
    """Scan JSONL history files for correction signals, write to trajectories."""
    state = _load_scan_state()
    jsonl_files = glob.glob(os.path.join(_PROJECTS_DIR, "*", "*.jsonl"))
    new_signals = 0

    for jpath in jsonl_files:
        fsize = os.path.getsize(jpath)
        prev_size = state.get(jpath, 0)
        if fsize <= prev_size:
            continue

        session_id = os.path.basename(jpath).replace(".jsonl", "")
        try:
            with open(jpath, "rb") as f:
                f.seek(max(0, prev_size - 1024))
                if prev_size > 1024:
                    f.readline()
                chunk = f.read(500_000).decode("utf-8", errors="replace")
        except OSError:
            continue

        lines = chunk.strip().split("\n")
        prev_assistant = ""
        for line in lines[-200:]:
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            msg_type = obj.get("type", "")
            msg = obj.get("message", {})
            content = msg.get("content", "") if isinstance(msg, dict) else ""
            if isinstance(content, list):
                content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))

            if msg_type == "assistant":
                prev_assistant = content[:200] if isinstance(content, str) else ""
            elif msg_type in ("human", "user") and isinstance(content, str):
                if _CORRECTION_RE.search(content[:200]):
                    append_event(session_id, {
                        "dir": "system", "type": "signal",
                        "signal": {
                            "type": "correction",
                            "user_msg": content[:200],
                            "context": prev_assistant,
                            "ts": time.time(),
                        }
                    })
                    new_signals += 1

        state[jpath] = fsize

    _save_scan_state(state)
    return new_signals


def scan_corrections(min_confidence: float = 0.7) -> list[dict]:
    """Scan all trajectories for correction signals, return candidate rules."""
    candidates = []
    try:
        files = [f for f in os.listdir(DATA_DIR) if f.endswith(".jsonl")]
    except FileNotFoundError:
        return []

    for fname in files:
        session_id = fname.replace(".jsonl", "")
        events = read_events(session_id, last_n=500)
        signals = [e for e in events if e.get("type") == "signal" and e.get("signal", {}).get("type") == "correction"]
        for sig_event in signals:
            sig = sig_event["signal"]
            candidates.append({
                "session_id": session_id,
                "user_msg": sig.get("user_msg", ""),
                "context": sig.get("context", ""),
                "ts": sig.get("ts", 0),
            })
    return candidates


def distill_to_rules(candidates: list[dict], existing_patterns: set[str] | None = None) -> list[dict]:
    """Convert correction candidates into heuristic rule proposals."""
    if existing_patterns is None:
        existing_patterns = _load_existing_patterns()

    rules = []
    for c in candidates:
        pattern = c["user_msg"][:100]
        if pattern in existing_patterns or len(pattern) < 5:
            continue
        existing_patterns.add(pattern)
        rules.append({
            "id": str(uuid.uuid4()),
            "pattern": f"User corrected: {pattern}",
            "strategy": f"Context was: {c['context'][:150]}. User said: {pattern}",
            "confidence": 0.6,
            "source": f"experience/distiller session={c['session_id'][:8]}",
            "usage_count": 0,
            "success_count": 0,
            "tags": ["auto-distilled", "correction"],
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
            "last_used": None,
            "active": True,
        })
    return rules


def _load_existing_patterns() -> set[str]:
    patterns = set()
    for rule in rules_svc.load_all():
        p = rule.get("pattern", "")
        if p.startswith("User corrected: "):
            patterns.add(p[len("User corrected: "):])
    return patterns


def run_distill(dry_run: bool = False) -> dict:
    """Main entry: scan, distill, optionally write rules. Returns summary."""
    candidates = scan_corrections()
    if not candidates:
        return {"candidates": 0, "new_rules": 0, "dry_run": dry_run}

    rules = distill_to_rules(candidates)
    if not dry_run and rules:
        for rule in rules:
            rules_svc.add_rule(
                pattern=rule["pattern"],
                strategy=rule["strategy"],
                source=rule["source"],
                confidence=rule["confidence"],
                tags=rule["tags"],
                rule_id=rule["id"],
                deduplicate=True,
            )

    return {"candidates": len(candidates), "new_rules": len(rules), "dry_run": dry_run, "rules": rules[:10]}
