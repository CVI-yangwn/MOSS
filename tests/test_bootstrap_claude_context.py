"""Execute bootstrap's actual profile writer without installing services."""
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def seed(tmp_path, context="", initial=None):
    path = tmp_path / "providers.json"
    if initial is not None:
        path.write_text(json.dumps(initial))
    source = (ROOT / "scripts/bootstrap.sh").read_text()
    block = source.split("<<'PYPROV'", 1)[1].split("\nPYPROV", 1)[0]
    block = block.split("\n", 1)[1]
    result = subprocess.run([sys.executable, "-", str(path)], input=block,
                            env={**os.environ, "MOSS_CLAUDE_CONTEXT_WINDOW": context,
                                 "ANTHROPIC_BASE_URL": "http://gateway.example",
                                 "ANTHROPIC_AUTH_TOKEN": "test-only"},
                            text=True, capture_output=True)
    return result, path


def test_bootstrap_persists_explicit_verified_window(tmp_path):
    result, path = seed(tmp_path, "1000000")
    assert result.returncode == 0, result.stderr
    assert json.loads(path.read_text())["profiles"]["ebill"]["context_window"] == "1000000"


def test_bootstrap_preserves_existing_and_other_profiles(tmp_path):
    initial = {"profiles": {"ebill": {"context_window": "1000000"},
                            "other": {"context_window": "200000", "api_key": "other-key"}}}
    result, path = seed(tmp_path, initial=initial)
    assert result.returncode == 0, result.stderr
    profiles = json.loads(path.read_text())["profiles"]
    assert profiles["ebill"]["context_window"] == "1000000"
    assert profiles["other"] == initial["profiles"]["other"]


def test_bootstrap_does_not_guess_window(tmp_path):
    result, path = seed(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "context_window" not in json.loads(path.read_text())["profiles"]["ebill"]
    assert "MOSS_CLAUDE_CONTEXT_WINDOW=1000000" in result.stderr


def test_bootstrap_rejects_invalid_window_without_rewriting(tmp_path):
    initial = {"profiles": {"ebill": {"context_window": "200000"}}}
    result, path = seed(tmp_path, "oops", initial)
    assert result.returncode != 0
    assert json.loads(path.read_text()) == initial
