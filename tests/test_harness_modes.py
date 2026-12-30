from moss.auth import CurrentUser
from moss.services import harness_modes


def test_capabilities_follow_drive_mode():
    tmux = harness_modes.session_capabilities({"harness": "claude", "alive": True, "tmuxSession": "s"})
    assert tmux["mode"] == "tmux" and tmux["remote"] and tmux["keys"] and not tmux["attachTerminal"]
    headless = harness_modes.session_capabilities({"harness": "claude", "alive": True, "headless": True})
    assert headless["mode"] == "headless" and not headless["remote"] and headless["attachTerminal"] and headless["queue"]
    rpc = harness_modes.session_capabilities({"harness": "dell-pi", "alive": True, "headlessRpc": True, "tmuxSession": "x"})
    assert rpc["mode"] == "rpc" and not rpc["remote"] and not rpc["attachTerminal"]
    dead = harness_modes.session_capabilities({"harness": "claude", "alive": False, "tmuxSession": "s"})
    assert dead["mode"] == "none" and not dead["chat"]


class FakeHeadless:
    def __init__(self, running=None):
        self.known = {"sid": {"owner": "user:alice", "cwd": "/w", "model": "m"}}
        self.running = running

    def is_headless_session(self, sid): return sid in self.known
    def running_pid(self, sid): return self.running
    def queued_count(self, sid): return 0
    def headless_session_meta(self, sid): return dict(self.known.get(sid) or {})
    def forget_session(self, sid): self.known.pop(sid, None)
    def adopt_session(self, sid, meta): self.known[sid] = meta


def _patch(monkeypatch, fake, create_result):
    import moss.ownership as ownership
    import moss.session_manager as sm
    from moss.services import agent_sessions
    calls = []
    monkeypatch.setattr(harness_modes, "_headless_module", lambda h: fake)
    monkeypatch.setattr(agent_sessions, "get_agent_session",
                        lambda sid, h=None: {"sessionId": sid, "harness": "claude", "alive": True,
                                             "headless": True, "ownerUserId": "user:alice", "cwd": "/w"})
    monkeypatch.setattr(agent_sessions, "clear_agent_session_cache", lambda: None)
    monkeypatch.setattr(ownership, "can_manage_session", lambda meta, user: True)
    monkeypatch.setattr(ownership, "set_tmux_owner", lambda name, user: calls.append(("owner", name, user.user_id)))
    monkeypatch.setattr(sm, "create_tmux_session", lambda *a, **k: calls.append(("create", a)) or create_result)
    return calls


def test_attach_terminal_resumes_same_id_in_tmux(monkeypatch):
    fake = FakeHeadless()
    calls = _patch(monkeypatch, fake, {"success": True, "name": "w-1"})
    result = harness_modes.attach_terminal("sid", "claude", CurrentUser("user:alice", "alice", True))
    assert result["success"] and result["tmuxSession"] == "w-1"
    create = next(c for c in calls if c[0] == "create")[1]
    assert create[1:5] == ("/w", "sid", True, "claude") and create[5] == "user:alice"
    assert ("owner", "w-1", "user:alice") in calls
    assert "sid" not in fake.known


def test_attach_terminal_failure_keeps_headless(monkeypatch):
    fake = FakeHeadless()
    _patch(monkeypatch, fake, {"success": False, "error": "boom"})
    result = harness_modes.attach_terminal("sid", "claude", CurrentUser("user:alice", "alice", True))
    assert not result["success"] and result["sessionPreserved"]
    assert fake.known["sid"]["cwd"] == "/w"


def test_attach_terminal_refuses_while_turn_runs(monkeypatch):
    fake = FakeHeadless(running=1234)
    calls = _patch(monkeypatch, fake, {"success": True, "name": "x"})
    result = harness_modes.attach_terminal("sid", "claude", CurrentUser("user:alice", "alice", True))
    assert result["code"] == "busy" and not calls and "sid" in fake.known


def test_trust_menu_moves_cursor_off_no_exit():
    from moss.session_manager import _menu_keys_to
    pane = " Is this a project you created or one you trust?\n ❯ No, exit\n   Yes, I trust this folder\n"
    assert _menu_keys_to(pane, "Yes, I trust") == ["Down"]
    old = " ❯ Yes, I trust this folder\n   No, exit\n"
    assert _menu_keys_to(old, "Yes, I trust") == []
