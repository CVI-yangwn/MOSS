from moss.services import agent_sessions as svc
from moss.auth import CurrentUser


def test_headless_registry_wins_over_display_tmux(monkeypatch):
    monkeypatch.setattr(svc, "get_agent_session", lambda *a: {"harness": "codex", "tmuxSession": "display-only"})
    monkeypatch.setattr(svc, "can_manage_session", lambda *a: True)
    monkeypatch.setattr(svc, "_headless_model_switch", lambda *a: {"success": True, "headless": True, "model": "new"})
    monkeypatch.setattr(svc, "clear_agent_session_cache", lambda: None)
    monkeypatch.setattr(svc.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not touch tmux")))
    assert svc.hot_switch_agent_model("sid", CurrentUser("user:alice", "alice"), "codex", "new")["headless"]
