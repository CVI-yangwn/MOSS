import json
import os
import subprocess

import pytest

HOOK = os.path.join(os.path.dirname(__file__), "..", "scripts", "hooks", "moss_bash_guard.sh")


def _run(command, env=None):
    """Return True when the guard blocks the command."""
    payload = json.dumps({"tool_input": {"command": command}})
    proc = subprocess.run(
        ["bash", HOOK],
        input=payload,
        capture_output=True,
        text=True,
        env={**os.environ, **(env or {})},
        timeout=30,
    )
    return proc.returncode != 0


# The guard must match what the shell would execute, not the raw text. Merely
# mentioning a server (dependency checks, greps) is not a launch; a quoted `|`
# used to read as a pipe, which made `grep -iE 'fast|uvicorn' x` look like a
# uvicorn launch in command position.
ALLOW = [
    "ls -la",
    "git status --short",
    "grep -iE 'fast|uvicorn|starlette|pydantic|flask' requirements.txt",
    "ls $SP | grep -iE 'fast|uvicorn|starlette' | sort -u",
    "pip list 2>/dev/null | grep -i uvicorn",
    "grep -rn localhost /etc/hosts",
    "cat requirements.txt | grep 'http.server'",
    "python3 -c \"import importlib.util as u; print(bool(u.find_spec('fastapi')))\"",
    "python - <<PY\nimport importlib.util as u\nfor m in ('fastapi','uvicorn'):\n    print(m, bool(u.find_spec(m)))\nPY",
    # Compliant launches, per the local-service-publish skill.
    "uvicorn app:app --host 0.0.0.0 --port 8123",
    "npm run dev -- --host 0.0.0.0 --port 8123",
]

DENY = [
    "uvicorn app:app",
    "uvicorn app:app --port 3000 --host 0.0.0.0",
    "uvicorn app:app --port 8000",
    "uvicorn app:app --host 127.0.0.1 --port 8000",
    "python -m uvicorn app:app --port 8000",
    ".venv/bin/uvicorn app:app --port 8000",
    "python -m http.server 3000",
    "flask run --port 3000",
    "npm run dev -- --port 3000",
    "cd app && npm run dev --port 3000",
    "PORT=3000 uvicorn app:app",
    "serve -s dist --port 3000",
    "nohup uvicorn app:app --port 3000",
    "sudo uvicorn app:app --port 3000",
    # A launch hidden in a shell payload is still a launch.
    'bash -c "uvicorn app:app --port 3000"',
    'eval "uvicorn app:app --port 3000"',
]


@pytest.mark.parametrize("command", ALLOW)
def test_guard_allows_non_launches(command):
    assert _run(command) is False, f"guard wrongly blocked: {command!r}"


@pytest.mark.parametrize("command", DENY)
def test_guard_blocks_launches(command):
    assert _run(command) is True, f"guard wrongly allowed: {command!r}"


def test_guard_denies_with_reason():
    proc = subprocess.run(
        ["bash", HOOK],
        input=json.dumps({"tool_input": {"command": "uvicorn app:app --port 3000"}}),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "local-service" in proc.stderr
