from types import SimpleNamespace

import subprocess

from moss.api import terminal
from moss.auth import CurrentUser


class Params(dict):
    def multi_items(self):
        return list(self.items())


def request_for(session: str, *, headers=None):
    return SimpleNamespace(query_params=Params(session=session), headers=headers or {}, cookies={})


def test_terminal_target_requires_readable_live_session(monkeypatch):
    monkeypatch.setattr(terminal, "get_agent_session", lambda sid: {"sessionId": sid, "tmuxSession": "pi-assistant"})
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("user:alice", "alice", True))
    monkeypatch.setattr(terminal, "can_read_session", lambda meta, user: True)

    assert terminal._terminal_target(request_for("agent-uuid")) == ("--tmux", "pi-assistant")
    assert terminal._terminal_target(request_for("tmux:pi-assistant")) == ("--tmux", "pi-assistant")


def test_terminal_target_rejects_invalid_or_forbidden_names(monkeypatch):
    monkeypatch.setattr(terminal, "get_agent_session", lambda sid: {"sessionId": sid})
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("user:bob", "bob", True))
    monkeypatch.setattr(terminal, "can_read_session", lambda meta, user: False)

    assert terminal._terminal_target(request_for("pi-assistant;rm -rf /")) == ()
    assert terminal._terminal_target(request_for("pi-assistant")) == ()
    assert terminal._terminal_target(request_for("")) == ()


def test_terminal_target_uses_authorized_metadata_not_client_pane(monkeypatch):
    calls = []
    def lookup(sid):
        calls.append(sid)
        return {"sessionId": sid, "tmuxSession": "data-cortex-opus55:0.0"} if sid == "agent-uuid" else None
    monkeypatch.setattr(terminal, "get_agent_session", lookup)
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("user:alice", "alice", True))
    monkeypatch.setattr(terminal, "can_read_session", lambda meta, user: True)
    request = SimpleNamespace(query_params=Params(session="agent-uuid", arg="evil:0.0"))
    assert terminal._terminal_target(request) == ("--tmux", "data-cortex-opus55:0.0")
    assert calls == ["agent-uuid"]


def test_terminal_target_recovers_ttyd_token_session_from_same_origin_referer(monkeypatch):
    monkeypatch.setattr(terminal, "get_agent_session", lambda sid: {"sessionId": sid, "tmuxSession": "data-cortex-opus55:0.0"})
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("user:alice", "alice", True))
    monkeypatch.setattr(terminal, "can_read_session", lambda meta, user: True)
    request = request_for("", headers={
        "host": "moss.example:8602",
        "referer": "http://moss.example:8602/terminal/?session=agent-uuid",
    })
    assert terminal._terminal_target(request) == ("--tmux", "data-cortex-opus55:0.0")


def test_terminal_target_rejects_cross_origin_referer(monkeypatch):
    request = request_for("", headers={
        "host": "moss.example:8602",
        "referer": "http://evil.example/terminal/?session=agent-uuid",
    })
    assert terminal._terminal_target(request) == ()


def test_resolve_tmux_pane_accepts_session_and_pane_targets(monkeypatch):
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "codex-data-cortex:0.0\n", "")
    monkeypatch.setattr(subprocess, "run", run)
    assert terminal._resolve_tmux_pane("codex-data-cortex") == "codex-data-cortex:0.0"
    assert calls[0][3] == "=codex-data-cortex"
    assert calls[0][4] == "-F"


def test_terminal_write_requires_write_permission(monkeypatch):
    monkeypatch.setattr(terminal, "get_agent_session", lambda sid: {"sessionId": sid, "tmuxSession": "moss"})
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("user:alice", "alice", True))
    monkeypatch.setattr(terminal, "can_read_session", lambda meta, user: True)
    monkeypatch.setattr(terminal, "can_write_session", lambda meta, user: False)
    assert terminal._terminal_target(request_for("tmux:moss")) == ("--tmux", "moss")
    assert terminal._terminal_target(request_for("tmux:moss"), write=True) == ()


def test_terminal_shell_open_to_any_visitor(monkeypatch):
    # User isolation here is a convenience (don't show other people's views),
    # not a security boundary: shell mode works without an authenticated login.
    request = request_for("", headers={})
    request.query_params = Params(mode="shell")
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("user:alice", "alice", True))
    assert terminal._terminal_target(request) == ("--shell",)
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("anon", "", False))
    assert terminal._terminal_target(request) == ("--shell",)


def test_mobile_tmux_name_remote_resolves_session(monkeypatch):
    monkeypatch.setattr(terminal, "get_agent_session", lambda sid: {"sessionId": sid, "tmuxSession": "moss"})
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("user:alice", "alice", True))
    monkeypatch.setattr(terminal, "can_read_session", lambda meta, user: True)
    request = request_for("agent-uuid")
    request.query_params = Params(session="agent-uuid", mode="remote")
    assert terminal._mobile_tmux_name(request) == "moss"


def test_mobile_shell_target_is_per_user_and_server_derived(monkeypatch):
    # The shell tmux name comes from the requester's own identity, never from
    # client input; `@`/`:` are sanitized so the name is a valid tmux target.
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        if command[:2] == ["tmux", "has-session"]:
            return subprocess.CompletedProcess(command, 1, "", "")  # not yet created
        return subprocess.CompletedProcess(command, 0, "", "")       # new-session OK
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("user:bob@example.com", "bob@example.com", True))
    request = request_for("evil-name")
    request.query_params = Params(session="evil-name", mode="shell")
    name = terminal._mobile_tmux_name(request, write=True)
    assert name == "moss-shell-user_bob_example_com"
    assert "evil-name" not in name
    # created the session detached with a login shell
    assert any(c[:3] == ["tmux", "new-session", "-d"] for c in calls)


def test_mobile_shell_target_reuses_existing_session(monkeypatch):
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")  # has-session OK
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(terminal, "current_user", lambda request: CurrentUser("user:alice", "alice", True))
    request = request_for("")
    request.query_params = Params(mode="shell")
    assert terminal._mobile_tmux_name(request) == "moss-shell-user_alice"
    assert all(c[:2] != ["tmux", "new-session"] for c in calls)  # no re-create


def test_agy_terminal_revalidates_current_uuid_and_uses_stable_pane(monkeypatch):
    from moss.agent_bridge.agy import AgyHarness
    from moss.agent_bridge.base import AgentSession
    live = AgentSession('agy','current','/workspace',alive=True,tmux_session='renamed:7',raw={'tmuxPaneId':'%101'})
    # Cached metadata still points the old UUID at an index now used by a sibling.
    monkeypatch.setattr(terminal,'get_agent_session',lambda sid, harness=None:{'harness':'agy','tmuxSession':'demo:1'})
    monkeypatch.setattr(AgyHarness,'_live_session',lambda self,sid: live if sid=='current' else None)
    monkeypatch.setattr(terminal,'current_user',lambda request:CurrentUser('user:alice','alice',True))
    monkeypatch.setattr(terminal,'can_read_session',lambda meta,user:True)
    monkeypatch.setattr(terminal,'can_write_session',lambda meta,user:meta.get('tmuxPaneId')=='%101')
    assert terminal._terminal_target(request_for('old'),write=True)==()
    req=request_for('current');req.query_params['harness']='agy'
    assert terminal._terminal_target(req,write=True)==('--tmux-pane','%101')
    assert terminal._mobile_tmux_name(req,write=True)=='%101'
    monkeypatch.setattr(terminal,'can_write_session',lambda meta,user:False)
    assert terminal._terminal_target(req,write=True)==()


def test_stable_pane_resolution_never_uses_window_index(monkeypatch):
    calls=[]
    def run(args,**kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args,0,'%101\n','')
    monkeypatch.setattr(subprocess,'run',run)
    assert terminal._resolve_tmux_pane('%101')=='%101'
    assert calls==[['tmux','display-message','-p','-t','%101','#{pane_id}']]


def test_agy_pending_terminal_does_not_depend_on_discovery_cache(monkeypatch):
    from moss.agent_bridge.agy import AgyHarness
    from moss.agent_bridge.base import AgentSession
    live=AgentSession('agy','tmux:agy:%101','',alive=True,raw={'tmuxPaneId':'%101'})
    monkeypatch.setattr(terminal,'get_agent_session',lambda sid, harness=None:None)
    monkeypatch.setattr(AgyHarness,'_live_session',lambda self,sid:live)
    monkeypatch.setattr(terminal,'current_user',lambda request:CurrentUser('user:alice','alice',True))
    monkeypatch.setattr(terminal,'can_read_session',lambda meta,user:True)
    req=request_for('tmux:agy:%101');req.query_params['harness']='agy'
    assert terminal._terminal_target(req)==('--tmux-pane','%101')
