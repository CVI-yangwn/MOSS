import json
import os
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOOKS = ROOT / "scripts" / "hooks"


def run_hook(name: str, payload: dict, env: dict | None = None) -> subprocess.CompletedProcess:
    merged_env = os.environ.copy()
    merged_env.update(env or {})
    return subprocess.run(
        ["bash", str(HOOKS / name)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=merged_env,
        timeout=10,
    )


def bash_payload(command: str) -> dict:
    return {
        "hookEventName": "PreToolUse",
        "sessionId": "test-session",
        "cwd": str(ROOT),
        "tool_input": {"command": command},
    }


def test_bash_guard_blocks_simple_http_server():
    result = run_hook(
        "moss_bash_guard.sh",
        bash_payload("python3 -m http.server 8001 --bind 0.0.0.0"),
    )

    assert result.returncode == 2
    assert "SimpleHTTPRequestHandler" in result.stderr


def test_bash_guard_blocks_dev_server_without_explicit_external_8xxx():
    result = run_hook("moss_bash_guard.sh", bash_payload("npm run dev"))

    assert result.returncode == 2
    assert "explicit unused 8xxx port" in result.stderr


def test_bash_guard_allows_compliant_8xxx_external_server():
    result = run_hook("moss_bash_guard.sh", bash_payload("vite --host 0.0.0.0 --port 8001"))

    assert result.returncode == 0
    assert result.stderr == ""


def test_bash_guard_codex_deny_json():
    result = run_hook(
        "moss_bash_guard.sh",
        bash_payload("npm run dev -- --host localhost --port 5173"),
        {"MOSS_HOOK_CODEX": "1"},
    )

    assert result.returncode == 0
    data = json.loads(result.stdout)
    assert data["decision"] == "deny"
    assert data["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_prompt_context_hook_does_not_inject_context_or_rules():
    result = run_hook(
        "moss_prompt_context.sh",
        {
            "hookEventName": "UserPromptSubmit",
            "sessionId": "prompt-session",
            "cwd": str(ROOT),
            "prompt": "start a local visualization preview",
        },
        {
            "MOSS_URL": "http://127.0.0.1:9",
            "MOSS_ENABLE_PROMPT_CONTEXT_HOOK": "1",
            "MOSS_PROMPT_CONTEXT_HOOK_SESSION": "1",
        },
    )

    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""
