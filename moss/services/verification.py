"""Result Verification service for MOSS.

Provides automated checks on session output, git state, and test runners
to validate that agent work completed successfully.
"""

import json
import os
import re
import shutil
import subprocess
import time
import uuid as uuid_mod
from pathlib import Path
from typing import Optional

from ..core.jsonl import load_jsonl, append_jsonl
from ..sessions.claude_discovery import discover_sessions, _find_session_tmux_pane


# ── Paths ────────────────────────────────────────────────────────────────────

_PERSIST_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "persist", "verifications",
)
_RESULTS_PATH = os.path.join(_PERSIST_DIR, "results.jsonl")
_CONFIG_PATH = os.path.join(_PERSIST_DIR, "config.json")

# ── Default config ───────────────────────────────────────────────────────────

_DEFAULT_CONFIG = {
    "run_tests": False,
    "block_on_secrets": True,
    "max_deletion_lines": 100,
}

# ── Error / success indicators ───────────────────────────────────────────────

_ERROR_PATTERNS = [
    re.compile(r"Traceback \(most recent call last\)", re.IGNORECASE),
    re.compile(r"^Error:", re.MULTILINE),
    re.compile(r"FAILED", re.IGNORECASE),
    re.compile(r"permission denied", re.IGNORECASE),
    re.compile(r"ModuleNotFoundError"),
    re.compile(r"SyntaxError"),
    re.compile(r"TypeError:"),
    re.compile(r"ValueError:"),
    re.compile(r"RuntimeError:"),
    re.compile(r"fatal:"),
]

_SUCCESS_PATTERNS = [
    re.compile(r"[0-9a-f]{7,40}"),  # commit hash
    re.compile(r"\bDone\b", re.IGNORECASE),
    re.compile(r"test[s]? passed", re.IGNORECASE),
    re.compile(r"All checks passed", re.IGNORECASE),
    re.compile(r"Successfully", re.IGNORECASE),
    re.compile(r"\bOK\b"),
    re.compile(r"created.*commit", re.IGNORECASE),
]

# ── Sensitive file patterns ──────────────────────────────────────────────────

_SECRET_PATTERNS = [
    re.compile(r"\.env$", re.IGNORECASE),
    re.compile(r"\.env\.", re.IGNORECASE),
    re.compile(r"credentials", re.IGNORECASE),
    re.compile(r"\.pem$", re.IGNORECASE),
    re.compile(r"SECRET", re.IGNORECASE),
    re.compile(r"\.key$", re.IGNORECASE),
    re.compile(r"id_rsa"),
    re.compile(r"\.p12$"),
    re.compile(r"token\.json", re.IGNORECASE),
]


# ── Check A: Heuristic status from tmux pane ────────────────────────────────

def check_heuristic_status(session_id: str) -> dict:
    """Capture pane tail (last 30 lines) and look for error/success indicators.

    Returns {"verdict": "pass"|"warn"|"fail", "details": "..."}
    """
    pane_target, _ = _find_session_tmux_pane(session_id)
    if not pane_target:
        return {
            "verdict": "warn",
            "details": "Could not find tmux pane for session; skipping heuristic check.",
        }

    # Capture last 30 lines from pane
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", pane_target, "-p", "-S", "-30"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return {
                "verdict": "warn",
                "details": f"tmux capture-pane failed: {result.stderr.strip()}",
            }
        content = result.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return {"verdict": "warn", "details": f"Cannot capture pane: {e}"}

    if not content.strip():
        return {"verdict": "warn", "details": "Pane content is empty."}

    # Check for errors
    errors_found = []
    for pat in _ERROR_PATTERNS:
        match = pat.search(content)
        if match:
            errors_found.append(match.group(0))

    # Check for success
    successes_found = []
    for pat in _SUCCESS_PATTERNS:
        match = pat.search(content)
        if match:
            successes_found.append(match.group(0))

    # Decide verdict
    if errors_found:
        return {
            "verdict": "fail",
            "details": f"Error indicators found: {', '.join(errors_found[:5])}",
        }
    elif successes_found:
        return {
            "verdict": "pass",
            "details": f"Success indicators found: {', '.join(successes_found[:5])}",
        }
    else:
        return {
            "verdict": "pass",
            "details": "No error indicators detected in pane output.",
        }


# ── Check B: Git sanity ─────────────────────────────────────────────────────

def check_git_sanity(cwd: str) -> dict:
    """Run git diff --stat in cwd and flag dangerous patterns.

    Returns {"verdict": "pass"|"warn"|"fail", "details": "...", "flags": [...]}
    """
    if not os.path.isdir(cwd):
        return {
            "verdict": "warn",
            "details": f"Directory does not exist: {cwd}",
            "flags": ["missing_dir"],
        }

    # Check if it's a git repo
    try:
        check = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            capture_output=True, text=True, timeout=10, cwd=cwd,
        )
        if check.returncode != 0:
            return {
                "verdict": "warn",
                "details": "Not a git repository.",
                "flags": ["not_git"],
            }
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {
            "verdict": "warn",
            "details": "Could not run git.",
            "flags": ["git_error"],
        }

    flags = []
    details_parts = []

    # Get unstaged diff stat
    try:
        unstaged = subprocess.run(
            ["git", "diff", "--stat"],
            capture_output=True, text=True, timeout=15, cwd=cwd,
        )
        cached = subprocess.run(
            ["git", "diff", "--cached", "--stat"],
            capture_output=True, text=True, timeout=15, cwd=cwd,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return {
            "verdict": "warn",
            "details": f"Git command error: {e}",
            "flags": ["git_error"],
        }

    combined_stat = (unstaged.stdout or "") + "\n" + (cached.stdout or "")
    combined_stat = combined_stat.strip()

    # Empty diff check
    if not combined_stat:
        return {
            "verdict": "pass",
            "details": "No changes detected (clean working tree).",
            "flags": ["empty_diff"],
        }

    # Get full diff to check file names and deletion counts
    try:
        full_diff = subprocess.run(
            ["git", "diff", "--numstat"],
            capture_output=True, text=True, timeout=15, cwd=cwd,
        )
        cached_diff = subprocess.run(
            ["git", "diff", "--cached", "--numstat"],
            capture_output=True, text=True, timeout=15, cwd=cwd,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        full_diff = cached_diff = None

    # Parse numstat for large deletions
    total_added = 0
    total_deleted = 0
    files_changed = []

    for output in [full_diff, cached_diff]:
        if not output or not output.stdout:
            continue
        for line in output.stdout.strip().split("\n"):
            if not line.strip():
                continue
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            added_str, deleted_str, filename = parts[0], parts[1], parts[2]
            files_changed.append(filename)
            try:
                added = int(added_str) if added_str != "-" else 0
                deleted = int(deleted_str) if deleted_str != "-" else 0
                total_added += added
                total_deleted += deleted
            except ValueError:
                continue

    # Flag: large deletions with no additions
    if total_deleted > 50 and total_added == 0:
        flags.append("large_deletion_no_addition")
        details_parts.append(
            f"Large deletion detected: {total_deleted} lines deleted, 0 added."
        )

    # Flag: sensitive files in diff
    sensitive_files = []
    for filename in files_changed:
        for pat in _SECRET_PATTERNS:
            if pat.search(filename):
                sensitive_files.append(filename)
                break

    if sensitive_files:
        flags.append("secrets_in_diff")
        details_parts.append(
            f"Sensitive files in diff: {', '.join(sensitive_files[:5])}"
        )

    # Determine verdict
    verdict = "pass"
    if "secrets_in_diff" in flags:
        verdict = "fail"
    elif "large_deletion_no_addition" in flags:
        verdict = "warn"

    if not details_parts:
        details_parts.append(
            f"Git diff: +{total_added} -{total_deleted} across {len(files_changed)} file(s)."
        )

    return {
        "verdict": verdict,
        "details": " ".join(details_parts),
        "flags": flags,
        "stats": {
            "added": total_added,
            "deleted": total_deleted,
            "files": len(files_changed),
        },
    }


# ── Check C: Test runner ─────────────────────────────────────────────────────

def check_test_runner(cwd: str, timeout: int = 120) -> dict:
    """Detect and run test framework in cwd.

    Returns {"verdict": "pass"|"fail", "details": "...", "output": "last 30 lines"}
    """
    if not os.path.isdir(cwd):
        return {
            "verdict": "fail",
            "details": f"Directory does not exist: {cwd}",
            "output": "",
        }

    # Detect test framework
    test_cmd = None

    # Check for pytest
    pytest_markers = ["pytest.ini", "pyproject.toml", "setup.cfg", "conftest.py"]
    for marker in pytest_markers:
        if os.path.isfile(os.path.join(cwd, marker)):
            if marker == "pyproject.toml":
                try:
                    with open(os.path.join(cwd, marker)) as f:
                        content = f.read()
                    if "pytest" in content or "tool.pytest" in content:
                        test_cmd = ["python3.10", "-m", "pytest", "--tb=short", "-q"]
                        break
                except OSError:
                    pass
            else:
                test_cmd = ["python3.10", "-m", "pytest", "--tb=short", "-q"]
                break

    # Check for npm test — but only if npm is actually installed AND the
    # package.json has a *real* test script (not the npm-generated placeholder
    # `echo "Error: no test specified" && exit 1`, which always exits non-zero).
    if not test_cmd:
        pkg_json = os.path.join(cwd, "package.json")
        if os.path.isfile(pkg_json) and shutil.which("npm"):
            try:
                with open(pkg_json) as f:
                    pkg = json.loads(f.read())
                scripts = pkg.get("scripts", {})
                test_script = scripts.get("test", "")
                if isinstance(test_script, str) and test_script.strip():
                    # npm-generated default is exactly:
                    #   echo "Error: no test specified" && exit 1
                    # Skip that, but run any real test script.
                    is_placeholder = "no test specified" in test_script.lower()
                    if not is_placeholder:
                        test_cmd = ["npm", "test"]
            except (OSError, json.JSONDecodeError):
                pass

    # Check for Makefile test target
    if not test_cmd:
        makefile = os.path.join(cwd, "Makefile")
        if os.path.isfile(makefile):
            try:
                with open(makefile) as f:
                    content = f.read()
                if re.search(r"^test:", content, re.MULTILINE):
                    test_cmd = ["make", "test"]
            except OSError:
                pass

    if not test_cmd:
        return {
            "verdict": "pass",
            "details": "No test framework detected; skipping.",
            "output": "",
        }

    # Run tests
    try:
        result = subprocess.run(
            test_cmd,
            capture_output=True, text=True,
            timeout=timeout, cwd=cwd,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
    except subprocess.TimeoutExpired:
        return {
            "verdict": "fail",
            "details": f"Tests timed out after {timeout}s.",
            "output": f"Command: {' '.join(test_cmd)}\nTimed out after {timeout}s",
        }
    except FileNotFoundError as e:
        return {
            "verdict": "fail",
            "details": f"Test command not found: {e}",
            "output": "",
        }

    combined_output = (result.stdout or "") + "\n" + (result.stderr or "")
    output_lines = combined_output.strip().split("\n")
    last_30 = "\n".join(output_lines[-30:])

    if result.returncode == 0:
        return {
            "verdict": "pass",
            "details": f"Tests passed (exit code 0). Command: {' '.join(test_cmd)}",
            "output": last_30,
        }
    else:
        return {
            "verdict": "fail",
            "details": f"Tests failed (exit code {result.returncode}). Command: {' '.join(test_cmd)}",
            "output": last_30,
        }


# ── Config management ────────────────────────────────────────────────────────

def get_config_for_cwd(cwd: str) -> dict:
    """Load config from persist/verifications/config.json and match cwd.

    Config format:
    {
        "defaults": {...},
        "patterns": [
            {"cwd_pattern": "*/my-project*", "run_tests": true, ...},
        ]
    }

    Returns matching config merged with defaults.
    """
    config = dict(_DEFAULT_CONFIG)

    if not os.path.isfile(_CONFIG_PATH):
        return config

    try:
        with open(_CONFIG_PATH) as f:
            data = json.loads(f.read())
    except (OSError, json.JSONDecodeError):
        return config

    # Apply defaults from config file
    if "defaults" in data and isinstance(data["defaults"], dict):
        for k, v in data["defaults"].items():
            if k in config:
                config[k] = v

    # Match patterns
    patterns = data.get("patterns", [])
    if isinstance(patterns, list):
        for entry in patterns:
            if not isinstance(entry, dict):
                continue
            pattern = entry.get("cwd_pattern", "")
            if not pattern:
                continue
            if _glob_match(cwd, pattern):
                for k, v in entry.items():
                    if k != "cwd_pattern" and k in _DEFAULT_CONFIG:
                        config[k] = v
                break  # First match wins

    return config


def _glob_match(path: str, pattern: str) -> bool:
    """Simple glob matching with ** support."""
    import fnmatch
    pattern = pattern.rstrip("/")
    path = path.rstrip("/")
    if "**" in pattern:
        regex = re.escape(pattern).replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
        return bool(re.match(regex + "$", path))
    return fnmatch.fnmatch(path, pattern)


def save_config(data: dict) -> None:
    """Save verification config to persist/verifications/config.json."""
    os.makedirs(_PERSIST_DIR, exist_ok=True)
    with open(_CONFIG_PATH, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_config() -> dict:
    """Load the full config file."""
    if not os.path.isfile(_CONFIG_PATH):
        return {"defaults": dict(_DEFAULT_CONFIG), "patterns": []}
    try:
        with open(_CONFIG_PATH) as f:
            return json.loads(f.read())
    except (OSError, json.JSONDecodeError):
        return {"defaults": dict(_DEFAULT_CONFIG), "patterns": []}


# ── Main verification orchestrator ──────────────────────────────────────────

def run_verification(
    session_id: str,
    cwd: str,
    config: Optional[dict] = None,
) -> dict:
    """Run all verification checks in sequence.

    Config defaults: {"run_tests": False, "block_on_secrets": True, "max_deletion_lines": 100}

    Runs checks A (heuristic) and B (git) always.
    Runs check C (tests) only if config["run_tests"] is True.

    Aggregates: fail if any fails, warn if any warns, pass otherwise.
    Saves result to persist/verifications/results.jsonl.
    Returns full result dict.
    """
    if config is None:
        config = get_config_for_cwd(cwd)
    else:
        merged = dict(_DEFAULT_CONFIG)
        merged.update(config)
        config = merged

    verification_id = str(uuid_mod.uuid4())
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    checks = {}

    # Check A: Heuristic status
    checks["heuristic"] = check_heuristic_status(session_id)

    # Check B: Git sanity
    git_result = check_git_sanity(cwd)
    checks["git"] = git_result

    # Apply config-based overrides to git check
    if config.get("block_on_secrets") and "secrets_in_diff" in git_result.get("flags", []):
        git_result["verdict"] = "fail"

    max_del = config.get("max_deletion_lines", 100)
    stats = git_result.get("stats", {})
    if stats.get("deleted", 0) > max_del and stats.get("added", 0) == 0:
        if git_result["verdict"] != "fail":
            git_result["verdict"] = "warn"
            git_result["details"] += f" Exceeds max_deletion_lines ({max_del})."

    # Check C: Test runner (only if configured)
    if config.get("run_tests"):
        timeout = config.get("test_timeout", 120)
        checks["tests"] = check_test_runner(cwd, timeout=timeout)

    # Aggregate verdict
    verdicts = [c["verdict"] for c in checks.values()]
    if "fail" in verdicts:
        overall = "fail"
    elif "warn" in verdicts:
        overall = "warn"
    else:
        overall = "pass"

    result = {
        "id": verification_id,
        "session_id": session_id,
        "cwd": cwd,
        "timestamp": timestamp,
        "overall_verdict": overall,
        "checks": checks,
        "config_used": config,
    }

    # Persist result
    append_jsonl(_RESULTS_PATH, result)

    return result


# ── Query results ────────────────────────────────────────────────────────────

def list_results(limit: int = 20, verdict: Optional[str] = None) -> list[dict]:
    """Load verification results, optionally filtered by verdict."""
    all_results = load_jsonl(_RESULTS_PATH)
    all_results.reverse()

    if verdict:
        all_results = [r for r in all_results if r.get("overall_verdict") == verdict]

    return all_results[:limit]
