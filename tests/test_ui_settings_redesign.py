"""Regression tests for the redesigned MOSS Settings UI & multi-harness CLI versions."""

import asyncio
import json
import subprocess
from pathlib import Path

from moss.api import settings as settings_api


REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_HTML = REPO_ROOT / "moss" / "static" / "index.html"
SETTINGS_CSS = REPO_ROOT / "moss" / "static" / "settings.css"


def _settings_panel_html() -> str:
    html = INDEX_HTML.read_text(encoding="utf-8")
    start = html.index('id="session-panel-settings"')
    end = html.index("<!-- Document Reader View", start)
    return html[start:end]


def test_settings_stylesheet_linked_and_responsive():
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert '/static/settings.css' in html
    assert SETTINGS_CSS.is_file()

    css = SETTINGS_CSS.read_text(encoding="utf-8")
    assert ".settings-shell" in css
    assert ".settings-switch" in css
    assert ".main.is-tiled .settings-shell" in css
    assert "#app.embed-mode .settings-shell" in css
    assert "@media (max-width: 920px)" in css


def test_settings_panel_is_categorized_and_preserves_all_ids():
    panel = _settings_panel_html()

    # Categorized navigation + 4 v-show sections (keeps all controls in DOM)
    assert 'class="settings-shell"' in panel
    assert 'class="settings-nav"' in panel
    for sec in ("appearance", "notifications", "models", "system"):
        assert f"settingsSection === '{sec}'" in panel

    # Isolated harness sub-tabs keep every harness form mounted via v-show
    for harness in ("claude", "codex", "agy", "hermes"):
        assert f"settingsHarnessTab === '{harness}'" in panel
    assert "settingsHarnessTab === 'pi'" not in panel

    # System & Maintenance lists all harnesses dynamically
    assert "v-for=\"item in harnessVersionRows\"" in panel
    assert ":id=\"`settings-cli-${item.id}`\"" in panel
    assert "@click=\"updateHarnessCli(item.id)\"" in panel
    assert "@click=\"loadHarnessVersions\"" in panel

    # Legacy <hr> wall and narrow 600px inline clamp are removed
    assert "<hr" not in panel
    assert "max-width:600px" not in panel

    # All critical test/accessibility IDs & hooks preserved
    for required in (
        'id="wechat-notify-card"',
        'id="settings-claude-base-url"',
        'id="settings-claude-api-key"',
        'id="settings-claude-model"',
        'id="settings-claude-context-window"',
        'id="settings-codex-base-url"',
        'id="settings-codex-api-key"',
        'id="settings-codex-model"',
        'id="settings-codex-provider"',
        'id="settings-agy-api-key"',
        'id="settings-agy-model"',
        'id="settings-hermes-provider"',
        'id="settings-hermes-model"',
        'id="settings-hermes-base-url"',
        'id="settings-hermes-api-key"',
        'class="theme-card"',
        ':aria-pressed="currentTheme === t.id"',
        'class="font-scale-picker"',
        'class="settings-switch"',
        ':class="{ armed: mossRestartArmed }"',
    ):
        assert required in panel, f"Missing {required} in Settings panel"


def test_settings_state_and_contextual_jump_wired():
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert "const settingsSection = ref('appearance');" in html
    assert "const settingsHarnessTab = ref('claude');" in html
    assert "settingsSection.value = 'models';" in html
    assert "coreThemes, eyeCareThemes, settingsSection, settingsHarnessTab" in html
    assert "harnessVersions, harnessVersionRows, loadingHarnessVersions, updatingHarness, harnessUpdateResults, loadHarnessVersions, updateHarnessCli" in html
    for hid in ("'claude'", "'codex'", "'agy'", "'hermes'"):
        assert f"id: {hid}" in html


def test_parse_cli_version_handles_all_harness_outputs():
    assert settings_api._parse_cli_version("claude", "2.1.296 (Claude Code)\n") == "2.1.296"
    assert settings_api._parse_cli_version("codex", "codex-cli 0.177.4\n") == "0.177.4"
    assert settings_api._parse_cli_version("agy", "1.6.5\n") == "1.6.5"
    hermes_out = (
        "Could not resolve the stable source release: <urlopen error timeout>\n"
        "Hermes Agent v1.0.0 (2026.9.24) · stable · local 2e0157dd9307\n"
        "Install directory: /tmp/hermes\n"
    )
    assert settings_api._parse_cli_version("hermes", hermes_out) == "1.0.0"


def test_get_harness_versions_returns_all_four_harnesses(monkeypatch):
    def fake_probe(harness: str) -> dict:
        return {
            "id": harness,
            "label": harness.upper(),
            "installed": True,
            "version": "1.2.3",
            "path": f"/usr/bin/{harness}",
            "can_update": True,
        }

    monkeypatch.setattr(settings_api, "_probe_harness_version", fake_probe)
    resp = asyncio.run(settings_api.get_harness_versions())
    payload = json.loads(resp.body)
    assert payload["ok"] is True
    ids = [item["id"] for item in payload["harnesses"]]
    assert ids == ["claude", "codex", "agy", "hermes"]


def test_update_harness_rejects_unknown_and_runs_for_valid(monkeypatch):
    from starlette.requests import Request

    def _req(username: str) -> Request:
        return Request({
            "type": "http",
            "method": "POST",
            "path": "/api/harness-update/codex",
            "headers": [
                (b"x-moss-username", username.encode()),
                (b"x-moss-user-id", f"user:{username}".encode()),
            ],
            "query_string": b"",
        })

    monkeypatch.setenv("MOSS_ADMIN_USERS", "opsadmin")
    denied = asyncio.run(settings_api.update_harness("codex", _req("regularuser")))
    assert denied.status_code == 403

    bad = asyncio.run(settings_api.update_harness("nonexistent", _req("opsadmin")))
    assert bad.status_code == 400
    assert json.loads(bad.body)["ok"] is False

    versions = iter(["0.177.4", "0.178.0"])

    def fake_probe(harness: str) -> dict:
        return {
            "id": harness,
            "label": "Codex",
            "installed": True,
            "version": next(versions),
            "path": "/usr/bin/codex",
            "can_update": True,
        }

    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="updated @openai/codex", stderr="")

    monkeypatch.setattr(settings_api, "_probe_harness_version", fake_probe)
    monkeypatch.setattr(settings_api, "_resolve_harness_cli", lambda h: ["/usr/bin/codex"])
    monkeypatch.setattr(subprocess, "run", fake_run)

    resp = asyncio.run(settings_api.update_harness("codex", _req("opsadmin")))
    data = json.loads(resp.body)
    assert data["ok"] is True
    assert data["harness"] == "codex"
    assert data["old_version"] == "0.177.4"
    assert data["new_version"] == "0.178.0"
    assert data["updated"] is True
    assert "@openai/codex" in captured["cmd"]


def test_build_harness_update_cmd_uses_managed_npm_prefix(tmp_path):
    prefix = tmp_path / "npm-global"
    bin_path = prefix / "bin" / "claude"
    bin_path.parent.mkdir(parents=True)
    bin_path.write_text("#!/bin/sh\n", encoding="utf-8")
    (prefix / "lib" / "node_modules" / "@anthropic-ai" / "claude-code").mkdir(parents=True)

    cmd, cwd = settings_api._build_harness_update_cmd("claude", [str(bin_path)])
    assert cwd is None
    assert "--prefix" in cmd
    assert str(prefix) in cmd
    assert "@anthropic-ai/claude-code" in cmd
