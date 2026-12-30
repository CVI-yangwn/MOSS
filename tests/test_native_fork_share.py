import subprocess

import pytest

from moss import agent_secrets, ownership, session_manager
from moss.agent_bridge.builtin import CodexHarness
from moss.auth import CurrentUser
from moss.services import agent_sessions as service


@pytest.fixture
def native(monkeypatch, tmp_path):
    actor = CurrentUser('user:actor', 'actor', True)
    history = tmp_path / 'source.jsonl'
    history.write_text('{}\n')
    source = {'sessionId': 'parent', 'localSessionId': 'parent-native',
              'harness': 'claude', 'cwd': '/shared', 'jsonlPath': str(history),
              'tmuxSession': 'parent-pane', 'capabilities': {'fork': True}}
    monkeypatch.setattr(ownership, 'STATE_FILE', str(tmp_path / 'owners.json'))
    monkeypatch.setattr(service, 'get_agent_session', lambda *_: source)
    monkeypatch.setattr(service, 'can_read_session', lambda *_: True)
    monkeypatch.setattr(service, 'can_manage_session', lambda *_: True)
    monkeypatch.setattr(service, '_SESSION_ID_CACHE', {})
    monkeypatch.setattr(service, 'clear_agent_session_cache', lambda: None)
    monkeypatch.setattr(service, '_wait_for_fork_process', lambda *_: True)
    monkeypatch.setenv('MOSS_FORK_IDENTITY_TIMEOUT', '0')
    # create_agent_session prechecks the actor's API key; keep the host's real
    # per-owner secrets out of the fork path under test.
    monkeypatch.setattr(agent_secrets, 'owner_has_credentials', lambda *_: True)
    # Exercise actual create_agent_session + fork_agent_session service paths;
    # replace only the harness/process boundary, never the fork operation.
    class Result:
        def public(self):
            return {'success': True, 'name': 'child-pane'}
    monkeypatch.setattr(service.default_registry, 'create_session', lambda *_: Result())
    monkeypatch.setattr(service.default_registry, 'names', lambda: ['claude', 'codex'])
    killed = []
    monkeypatch.setattr(session_manager, 'kill_tmux_session',
                        lambda name: killed.append(name) or {'success': True})
    return actor, source, killed


@pytest.mark.parametrize('harness', ['claude', 'codex'])
def test_native_share_missing_creation_id_resolves_exact_child(native, monkeypatch, harness):
    actor, source, killed = native
    source['harness'] = harness
    if harness == 'claude':
        monkeypatch.setattr(service.subprocess, 'run', lambda *a, **k:
                            subprocess.CompletedProcess(a, 0, '/dev/pts/child\n', ''))
        monkeypatch.setattr(session_manager, '_read_authoritative_pane_sessions', lambda ttys: [
            {'sid': 'wrong-same-cwd', 'pane_target': 'other-pane:0.0'},
            {'sid': 'child-native', 'pane_target': 'child-pane:0.0'}])
    else:
        def linked(name, *, exact=False):
            assert name == 'child-pane' and exact
            return {'sessionId': 'child-native', 'jsonlPath': '/child/rollout.jsonl'}
        monkeypatch.setattr(CodexHarness, '_linked_jsonl_session_for_tmux', linked)
    result = service.share_agent_session('parent', actor, 'bob', 'read', harness, mode='fork')
    assert result['success'], result
    assert result['sessionId'] == result['childSessionId'] == 'child-native'
    assert ownership.get_session_owner('child-native')['user_id'] == actor.user_id
    assert ownership.list_session_shares(harness + ':child-native')
    assert not ownership.list_session_shares(harness + ':parent')
    assert not killed


@pytest.mark.parametrize('sid', ['', 'parent', 'parent-native', 'tmux:child-pane'])
def test_unresolved_identity_fails_and_cleans(native, monkeypatch, sid):
    actor, source, killed = native
    source['harness'] = 'codex'
    monkeypatch.setattr(CodexHarness, '_linked_jsonl_session_for_tmux',
                        lambda *a, **k: {'sessionId': sid})
    result = service.share_agent_session('parent', actor, 'bob', 'read', 'codex', mode='fork')
    assert not result['success'] and result['identityFailed'] and result['cleanedUp']
    assert killed == ['child-pane']
    assert ownership.get_tmux_owner('child-pane') is None
    assert not ownership.list_session_shares('codex:parent')


def test_exact_codex_does_not_use_unmapped_discovery(monkeypatch):
    from moss.agent_bridge import builtin
    monkeypatch.setattr(builtin.subprocess, 'run', lambda *a, **k:
                        subprocess.CompletedProcess(a, 0, '', ''))
    def discovery(force_refresh=False):
        assert force_refresh
        return [{'sessionId': 'guess', 'jsonlPath': '/guess', 'inTmux': None, 'alive': False}]
    monkeypatch.setattr(builtin, 'discover_codex_sessions', discovery)
    assert CodexHarness._linked_jsonl_session_for_tmux('child', exact=True) is None


def test_grant_rollback_load_modify_save_all_locked(native, monkeypatch):
    actor, source, killed = native
    source['harness'] = 'codex'
    monkeypatch.setattr(CodexHarness, '_linked_jsonl_session_for_tmux',
                        lambda *a, **k: {'sessionId': 'child-native'})
    real_load, real_save = ownership._load, ownership._save
    checking = [False]
    def load():
        if checking[0]:
            assert getattr(ownership._STATE_TRANSACTION, 'depth', 0) > 0
        return real_load()
    def save(state):
        if checking[0]:
            assert getattr(ownership._STATE_TRANSACTION, 'depth', 0) > 0
        return real_save(state)
    def grant(*args):
        ownership.grant_session_share(*args)
        ownership.set_session_owner('unrelated', actor)
        checking[0] = True
        raise ValueError('partial grant failure')
    monkeypatch.setattr(ownership, '_load', load)
    monkeypatch.setattr(ownership, '_save', save)
    monkeypatch.setattr(service, 'grant_session_share', grant)
    result = service.share_agent_session('parent', actor, 'bob', 'read', 'codex', mode='fork')
    checking[0] = False
    assert not result['success'] and result['cleanedUp'], result
    assert not ownership.get_session_owner('child-native')
    assert ownership.get_session_owner('unrelated')
    assert not ownership.list_session_shares('codex:child-native')


def test_native_identity_waits_past_parent_metadata(native, monkeypatch):
    actor, source, killed = native
    source['harness'] = 'codex'
    monkeypatch.setenv('MOSS_FORK_IDENTITY_TIMEOUT', '1')
    observations = iter([None, {'sessionId': 'parent-native'}, {'sessionId': 'child-native'}])
    monkeypatch.setattr(CodexHarness, '_linked_jsonl_session_for_tmux',
                        lambda *a, **k: next(observations))
    monkeypatch.setattr(service.time, 'sleep', lambda *_: None)
    result = service.share_agent_session('parent', actor, 'bob', 'write', 'codex', mode='fork')
    assert result['success'] and result['sessionId'] == 'child-native'
    assert not killed


def test_native_identity_conflicting_owner_is_not_overwritten(native, monkeypatch):
    actor, source, killed = native
    source['harness'] = 'codex'
    other = CurrentUser('user:other', 'other', False)
    ownership.set_session_owner('conflicting-native', other)
    monkeypatch.setattr(CodexHarness, '_linked_jsonl_session_for_tmux',
                        lambda *a, **k: {'sessionId': 'conflicting-native'})
    result = service.share_agent_session('parent', actor, 'bob', 'read', 'codex', mode='fork')
    assert not result['success'] and result['cleanedUp']
    assert killed == ['child-pane']
    assert ownership.get_session_owner('conflicting-native')['user_id'] == other.user_id
