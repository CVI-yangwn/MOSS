"""Tests for per-user personal sticky notes (service, API, and frontend hooks)."""

from __future__ import annotations

import pathlib

from fastapi import FastAPI
from fastapi.testclient import TestClient

from moss.api import notes as notes_api
from moss.auth import CurrentUser
from moss.services import notes as notes_service


def _build_client(monkeypatch, tmp_path, active_user: dict[str, CurrentUser]) -> TestClient:
    monkeypatch.setattr(notes_service, "NOTES_DIR", str(tmp_path / "notes"))
    monkeypatch.setattr(notes_api, "current_user", lambda _req: active_user["current"])
    app = FastAPI()
    app.include_router(notes_api.router)
    return TestClient(app)


def test_notes_api_global_session_links_and_isolation(monkeypatch, tmp_path):
    alice = CurrentUser(user_id="alice", username="alice")
    bob = CurrentUser(user_id="bob", username="bob")
    active = {"current": alice}
    client = _build_client(monkeypatch, tmp_path, active)

    # Empty defaults
    r0 = client.get("/api/notes")
    assert r0.status_code == 200
    assert r0.json()["global"]["content"] == ""
    assert r0.json()["sessions"] == {}

    # Save global note with clickable session links (duplicate link gets deduped)
    r1 = client.put(
        "/api/notes",
        json={
            "scope": "global",
            "content": "- [ ] 修便签功能\n• [society/c] 检查日志",
            "links": [
                {"key": "claude:s1", "sessionId": "s1", "harness": "claude", "tmuxSession": "society:c", "label": "society/c"},
                {"key": "claude:s1", "sessionId": "s1", "harness": "claude", "tmuxSession": "society:c", "label": "dup"},
            ],
        },
    )
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["ok"] is True
    assert "修便签功能" in body1["global"]["content"]
    assert len(body1["global"]["links"]) == 1
    assert body1["global"]["links"][0]["label"] == "society/c"

    # Save per-session note
    r2 = client.put(
        "/api/notes",
        json={
            "scope": "session",
            "sessionKey": "claude:s1",
            "label": "society/c",
            "content": "正在排查 compact 摘要问题",
            "links": [],
        },
    )
    assert r2.status_code == 200
    assert r2.json()["sessions"]["claude:s1"]["content"] == "正在排查 compact 摘要问题"

    # Isolation: Bob does not see Alice's notes
    active["current"] = bob
    rb = client.get("/api/notes")
    assert rb.status_code == 200
    assert rb.json()["global"]["content"] == ""
    assert rb.json()["sessions"] == {}

    # Clearing a session note removes its key cleanly
    active["current"] = alice
    r3 = client.put(
        "/api/notes",
        json={"scope": "session", "sessionKey": "claude:s1", "content": "   ", "links": []},
    )
    assert r3.status_code == 200
    assert "claude:s1" not in r3.json()["sessions"]


def test_notes_api_validation_and_safe_filename(monkeypatch, tmp_path):
    weird = CurrentUser(user_id="../../etc/passwd", username="weird")
    active = {"current": weird}
    client = _build_client(monkeypatch, tmp_path, active)

    bad_scope = client.put("/api/notes", json={"scope": "invalid", "content": "x"})
    assert bad_scope.status_code == 400

    missing_key = client.put("/api/notes", json={"scope": "session", "sessionKey": "", "content": "x"})
    assert missing_key.status_code == 400

    ok = client.put("/api/notes", json={"scope": "global", "content": "safe"})
    assert ok.status_code == 200
    saved_files = list((tmp_path / "notes").glob("*.json"))
    assert len(saved_files) == 1
    assert saved_files[0].parent == (tmp_path / "notes")


def test_frontend_sticky_note_hooks_present():
    html = pathlib.Path("moss/static/index.html").read_text(encoding="utf-8")
    for needle in (
        'class="sticky-note-card"',
        'class="sticky-note-split"',
        'class="sticky-note-splitter"',
        "startStickyNoteResize('se'",
        "startStickyNoteSplitDrag",
        "_stickySessionDisplayName",
        "stickyLinkDisplayLabel",
        "insertCurrentSessionToSticky",
        "jumpToStickyLink",
        "sidebar-note-badge",
        "fetch('/api/notes'",
    ):
        assert needle in html
    assert 'sidebar-head-extra" @click="toggleStickyNote()' not in html

    import json
    import re
    import subprocess

    m = re.search(
        r"(function _stickySessionDisplayName\([\s\S]*?function stickyLinkDisplayLabel\([\s\S]*?\n    \})",
        html,
    )
    assert m, "_stickySessionDisplayName block not found"
    script = f"""
const tmuxTree = {{ value: [{{ name: 'society', windows: [{{ index: 2, name: 'c', agent: {{ sessionId: 's1', paneId: '%12' }} }}] }}] }};
const sessions = {{ value: [{{ sessionId: 's1', localSessionId: 's1', inTmux: 'society:2', cwdShort: 'society', harness: 'claude' }}] }};
function localAgentSessionId(s) {{ return s.localSessionId || s.sessionId || ''; }}
function sessionKey(s) {{ return `${{s.harness || 'claude'}}:${{s.sessionId}}`; }}
{m.group(1)}
console.log(JSON.stringify({{
  sessLabel: _stickySessionDisplayName(sessions.value[0]),
  oldNumericLink: stickyLinkDisplayLabel({{ key: 'claude:s1', sessionId: 's1', tmuxSession: 'society:2', label: 'society:2' }}),
  offlineNumericLink: stickyLinkDisplayLabel({{ key: 'claude:other', sessionId: 'other', tmuxSession: 'society:2', label: 'society:2' }}),
}}));
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    out = json.loads(res.stdout.strip())
    assert out["sessLabel"] == "society/c"
    assert out["oldNumericLink"] == "society/c"
    assert out["offlineNumericLink"] == "society/c"
