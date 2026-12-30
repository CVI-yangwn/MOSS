"""Session cards say why a session needs its owner (question / blocked / unread)."""

from pathlib import Path

import pytest

from moss import ownership
from moss.auth import CurrentUser
from moss.services import agent_sessions as ag
from moss.session_manager import _WAITING_PATTERNS

HTML = (Path(__file__).resolve().parents[1] / "moss" / "static" / "index.html").read_text(encoding="utf-8")
USER = CurrentUser(user_id="user:t", username="t", authenticated=True)


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))


def _s(status="idle", last="2026-11-02T10:00:00Z", alive=True):
    return {"sessionId": "s1", "harness": "claude", "alive": alive, "runtimeStatus": status, "lastActivity": last}


@pytest.mark.parametrize("kind,want", [("prompt", "question"), ("choice", "question"), ("plan", "question"),
                                       ("permission", "blocked"), ("dialog", "blocked"), ("trust", "blocked")])
def test_waiting_kind_maps_to_question_or_blocked(kind, want):
    assert ag.session_attention(_s("waiting"), kind, None) == want


def test_unread_only_after_seen_and_idle():
    assert ag.session_attention(_s("idle"), "", "2026-11-02T09:00:00Z") == "unread"
    assert ag.session_attention(_s("idle"), "", "2026-11-02T10:00:00Z") == ""
    assert ag.session_attention(_s("working"), "", "2026-11-02T09:00:00Z") == ""
    assert ag.session_attention(_s("idle", alive=False), "", "2026-11-02T09:00:00Z") == ""
    # never looked at: no mark -> no badge (a baseline is seeded instead)
    assert ag.session_attention(_s("idle"), "", None) == ""


def test_annotate_seeds_baseline_then_flags_new_activity():
    sessions = [_s("idle", "2026-11-02T10:00:00Z")]
    ag._annotate_attention(USER, sessions)
    assert sessions[0]["attention"] == "" and sessions[0]["attentionKey"] == "claude:s1"
    assert ownership.get_session_seen(USER) == {"claude:s1": "2026-11-02T10:00:00Z"}

    later = [_s("idle", "2026-11-02T11:00:00Z")]
    ag._annotate_attention(USER, later)
    assert later[0]["attention"] == "unread"

    ownership.mark_sessions_seen(USER, {"claude:s1": "2026-11-02T11:00:00Z"})
    again = [_s("idle", "2026-11-02T11:00:00Z")]
    ag._annotate_attention(USER, again)
    assert again[0]["attention"] == ""


def test_seen_marks_never_move_backwards():
    ownership.mark_sessions_seen(USER, {"claude:s1": "2026-11-02T11:00:00Z"})
    ownership.mark_sessions_seen(USER, {"claude:s1": "2026-11-02T09:00:00Z"})
    ownership.mark_sessions_seen(USER, {"claude:s1": "2026-11-02T12:00:00Z"}, only_missing=True)
    assert ownership.get_session_seen(USER)["claude:s1"] == "2026-11-02T11:00:00Z"


def test_claude_settings_dialog_is_detected_as_blocking():
    pane = "Make auto mode your default permission mode?\n ❯ Yes, set auto mode as my default permission mode\n   No, keep don't ask"
    kinds = [kind for pattern, kind, _ in _WAITING_PATTERNS if pattern.search(pane)]
    assert "dialog" in kinds


def test_ui_shows_attention_and_jump_bar():
    assert "sessionAttentionLabel(entry.session)" in HTML
    assert 'class="needs-you-bar"' in HTML and "jumpToNextNeedsYou()" in HTML
    assert "'/api/auth/session-seen'" in HTML


def test_group_drops_members_with_empty_session_id():
    raw = {"id": "g1", "name": "x", "members": ["local:claude:abc", "local:pi:", "local:claude:abc"]}
    assert ownership._normalize_group(raw)["members"] == ["local:claude:abc"]
    with pytest.raises(ValueError):
        ownership.set_session_group_member(USER, "g1", "local:pi:", member=True)


def test_composer_supports_interleaved_quotes_without_enter_send():
    assert 'class="composer-segments"' in HTML and "function takeComposerMarkdown()" in HTML
    seg = HTML.split("function onSegmentKeydown(e, index) {", 1)[1].split("\n    }", 1)[0]
    assert "(e.ctrlKey || e.metaKey)" in seg and "sendMessage()" in seg
