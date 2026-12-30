"""RulesStore — unified heuristic rules storage with token-based matching.

Ported from TriMinistryOS HeuristicStore. This is the single source of truth
for all heuristic rules across MOSS and all Claude Code sessions.
"""

import json
import math
import os
import re
import threading
import time
import uuid

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RULES_PATH = os.environ.get("HEURISTIC_RULES_PATH", os.path.join(_REPO_ROOT, "data", "rules", "rules.jsonl"))
LEGACY_RULES_PATH = os.path.join(_REPO_ROOT, "moss", "data", "rules", "rules.jsonl")

_lock = threading.Lock()


def _tokenize(text: str) -> set[str]:
    """Tokenize text — English words + CJK bigrams."""
    text_lower = text.lower()
    tokens = set(re.findall(r"[a-z][a-z0-9_]+", text_lower))
    cjk_chars = re.findall(r"[一-鿿]", text_lower)
    for i in range(len(cjk_chars) - 1):
        tokens.add(cjk_chars[i] + cjk_chars[i + 1])
    tokens.update(cjk_chars)
    return tokens


def _ensure_dir():
    os.makedirs(os.path.dirname(RULES_PATH), exist_ok=True)


def load_all() -> list[dict]:
    """Load all rules from JSONL file."""
    if not os.path.isfile(RULES_PATH):
        return []
    rules = []
    with open(RULES_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rules.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rules


def get_rule(rule_id: str) -> dict | None:
    """Get a single rule by ID."""
    for r in load_all():
        if r.get("id") == rule_id:
            return r
    return None


def add_rule(
    pattern: str,
    strategy: str,
    source: str = "",
    confidence: float = 0.5,
    tags: list[str] | None = None,
    rule_id: str | None = None,
    deduplicate: bool = True,
) -> dict | None:
    """Add a rule. Returns the rule dict, or None if duplicate."""
    rule = {
        "id": rule_id or str(uuid.uuid4()),
        "pattern": pattern,
        "strategy": strategy,
        "confidence": confidence,
        "source": source,
        "usage_count": 1 if confidence > 0.5 else 0,
        "success_count": 1 if confidence > 0.5 else 0,
        "tags": tags or [],
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
        "last_used": None,
        "active": True,
    }

    with _lock:
        if deduplicate and _is_duplicate(rule["pattern"]):
            return None

        _ensure_dir()
        with open(RULES_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rule, ensure_ascii=False) + "\n")

    return rule


def update_rule(rule_id: str, updates: dict) -> dict | None:
    """Partial update of a rule. Returns updated rule or None if not found."""
    allowed_fields = {"pattern", "strategy", "confidence", "source", "tags", "active", "usage_count", "success_count", "last_used"}
    with _lock:
        rules = load_all()
        target = None
        for r in rules:
            if r.get("id") == rule_id:
                target = r
                break
        if target is None:
            return None
        for k, v in updates.items():
            if k in allowed_fields:
                target[k] = v
        _rewrite_all(rules)
        return target


def delete_rule(rule_id: str, hard: bool = False) -> bool:
    """Delete a rule. Soft delete sets active=False; hard removes entirely."""
    with _lock:
        rules = load_all()
        if hard:
            new_rules = [r for r in rules if r.get("id") != rule_id]
            if len(new_rules) == len(rules):
                return False
            _rewrite_all(new_rules)
        else:
            found = False
            for r in rules:
                if r.get("id") == rule_id:
                    r["active"] = False
                    found = True
                    break
            if not found:
                return False
            _rewrite_all(rules)
    return True


def match_rules(query: str, top_k: int = 5, source_filter: str | None = None) -> list[dict]:
    """Find relevant rules by token-based semantic matching."""
    all_rules = load_all()
    active = [r for r in all_rules if r.get("active", True) and r.get("confidence", 0) >= 0.3]
    if source_filter:
        active = [r for r in active if r.get("source", "") == source_filter]

    query_tokens = _tokenize(query)
    if not query_tokens:
        return []

    scored: list[tuple[float, dict]] = []
    for r in active:
        r_tokens = _tokenize(r.get("pattern", ""))
        tag_tokens = set(w.lower() for t in r.get("tags", []) for w in re.findall(r"\w+", t))
        all_tokens = r_tokens | tag_tokens
        if not all_tokens:
            continue

        overlap = len(query_tokens & all_tokens)
        if overlap == 0:
            continue

        score = overlap * r.get("confidence", 0.5) * math.log2(r.get("usage_count", 0) + 2)
        scored.append((score, r))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [r for _, r in scored[:top_k]]


def record_outcome(rule_id: str, success: bool) -> bool:
    """Record usage outcome, update confidence."""
    with _lock:
        rules = load_all()
        for r in rules:
            if r.get("id") == rule_id:
                r["usage_count"] = r.get("usage_count", 0) + 1
                if success:
                    r["success_count"] = r.get("success_count", 0) + 1
                usage = r["usage_count"]
                r["confidence"] = r["success_count"] / usage if usage > 0 else 0.5
                r["last_used"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
                _rewrite_all(rules)
                return True
    return False


def compile_for_prompt(query: str, max_rules: int = 5, source_filter: str | None = None) -> str:
    """Compile matched rules into prompt-injectable markdown."""
    matched = match_rules(query, top_k=max_rules, source_filter=source_filter)
    if not matched:
        return ""

    lines = ["## Learned Heuristics (from past experience)\n"]
    for i, r in enumerate(matched, 1):
        conf_pct = int(r.get("confidence", 0.5) * 100)
        src_tag = f" [{r.get('source', '')}]" if r.get("source") else ""
        lines.append(
            f"{i}. **[{conf_pct}% conf, {r.get('usage_count', 0)}x]{src_tag}** "
            f"When: {r.get('pattern', '')}\n   → {r.get('strategy', '')}"
        )
    lines.append("")
    return "\n".join(lines)


def prune_rules(min_confidence: float = 0.3, min_usage: int = 3) -> int:
    """Deactivate low-performing rules. Returns count pruned."""
    with _lock:
        rules = load_all()
        pruned = 0
        for r in rules:
            if (r.get("active", True)
                and r.get("usage_count", 0) >= min_usage
                and r.get("confidence", 0.5) < min_confidence):
                r["active"] = False
                pruned += 1
        if pruned:
            _rewrite_all(rules)
        return pruned


def get_stats(source_filter: str | None = None) -> dict:
    """Aggregate statistics."""
    all_rules = load_all()
    active = [r for r in all_rules if r.get("active", True)]
    if source_filter:
        active = [r for r in active if r.get("source", "") == source_filter]

    by_source: dict[str, int] = {}
    by_tag: dict[str, int] = {}
    for r in active:
        src = r.get("source", "unknown")
        by_source[src] = by_source.get(src, 0) + 1
        for t in r.get("tags", []):
            by_tag[t] = by_tag.get(t, 0) + 1

    return {
        "total_rules": len(all_rules),
        "active_rules": len(active),
        "avg_confidence": (
            sum(r.get("confidence", 0) for r in active) / len(active) if active else 0
        ),
        "total_usage": sum(r.get("usage_count", 0) for r in active),
        "by_source": by_source,
        "by_tag": by_tag,
    }


def migrate_legacy_store(
    legacy_path: str | None = None,
    min_confidence: float = 0.8,
) -> dict[str, int]:
    """Import useful rules written to the pre-fix package-local store."""
    path = legacy_path or LEGACY_RULES_PATH
    result = {"found": 0, "imported": 0, "duplicates": 0, "skipped": 0}
    if os.path.realpath(path) == os.path.realpath(RULES_PATH) or not os.path.isfile(path):
        return result

    try:
        with open(path, encoding="utf-8") as f:
            legacy_rules = [json.loads(line) for line in f if line.strip()]
    except (OSError, json.JSONDecodeError):
        return result

    result["found"] = len(legacy_rules)
    for rule in legacy_rules:
        if not rule.get("active", True) or float(rule.get("confidence", 0)) < min_confidence:
            result["skipped"] += 1
            continue
        created = add_rule(
            pattern=str(rule.get("pattern") or ""),
            strategy=str(rule.get("strategy") or ""),
            source=str(rule.get("source") or "legacy-moss-store"),
            confidence=float(rule.get("confidence", min_confidence)),
            tags=list(rule.get("tags") or []) + ["legacy-store-migration"],
            rule_id=str(rule.get("id") or uuid.uuid4()),
            deduplicate=True,
        )
        if created is None:
            result["duplicates"] += 1
        else:
            result["imported"] += 1
    return result


def _is_duplicate(pattern: str) -> bool:
    """Check if a rule with >70% token overlap already exists."""
    new_tokens = _tokenize(pattern)
    if not new_tokens:
        return False
    for r in load_all():
        if not r.get("active", True):
            continue
        existing_tokens = _tokenize(r.get("pattern", ""))
        if not existing_tokens:
            continue
        overlap = len(new_tokens & existing_tokens) / max(len(new_tokens), len(existing_tokens))
        if overlap > 0.7:
            return True
    return False


def _rewrite_all(rules: list[dict]):
    """Rewrite entire rules file (caller must hold _lock)."""
    _ensure_dir()
    with open(RULES_PATH, "w", encoding="utf-8") as f:
        for r in rules:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
