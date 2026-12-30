import subprocess
from types import SimpleNamespace

import pytest
from moss import session_manager as sm


@pytest.mark.parametrize('error', [b"can't find session: gone", b'no server running on /tmp/tmux/default', b'error connecting to /tmp/tmux/default (No such file or directory)'])
def test_already_exited(monkeypatch, error):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=1, stderr=error)
    monkeypatch.setattr(sm.subprocess, 'run', run)
    assert sm.kill_tmux_session('gone')['alreadyStopped']
    assert calls == [['tmux', 'has-session', '-t', '=gone']]


def test_inspection_error_not_absence(monkeypatch):
    monkeypatch.setattr(sm.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1, stderr=b'Permission denied'))
    assert not sm.kill_tmux_session('gone')['success']


def test_exit_during_stop(monkeypatch):
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if args[1] == 'kill-session':
            raise subprocess.CalledProcessError(1, args, stderr=b"can't find session: gone")
        return SimpleNamespace(returncode=0, stderr=b'')
    monkeypatch.setattr(sm.subprocess, 'run', run)
    monkeypatch.setattr(sm.time, 'sleep', lambda _: None)
    assert sm.kill_tmux_session('gone')['alreadyStopped']
    assert all('=gone' in args for args in calls)


def test_codex_hide_after_absent_tmux(monkeypatch):
    from moss.services import agent_sessions as service
    from moss.agent_bridge.base import HarnessResult
    meta = {'sessionId': 'canary', 'harness': 'codex'}
    monkeypatch.setattr(service, 'get_agent_session', lambda *a: meta)
    monkeypatch.setattr(service, 'can_manage_session', lambda *a: True)
    monkeypatch.setattr(service.default_registry, 'kill_session', lambda *a: HarnessResult(True, {'alreadyStopped': True}))
    hidden = []
    monkeypatch.setattr(service, 'hide_session', lambda sid, user: hidden.append(sid))
    monkeypatch.setattr(service, 'mark_fork_family_member_ended', lambda *a: {'updated': 0})
    monkeypatch.setattr(service, 'remove_session_from_all_groups', lambda *a: None)
    monkeypatch.setattr(service, 'clear_agent_session_cache', lambda: None)
    assert service.kill_agent_session('canary', object(), 'codex')['success']
    assert hidden == ['canary']
