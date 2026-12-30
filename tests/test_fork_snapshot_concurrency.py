import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from moss import session_manager as sm
from moss.agent_bridge import builtin
from moss.agent_bridge.base import AgentSessionCreate

SID = '12345678-1234-1234-1234-123456789abc'


def source_file(path, text, *, codex=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    if codex:
        records = [
            {'type': 'session_meta', 'payload': {'id': SID, 'cwd': str(path.parent)}},
            {'timestamp': '2026-01-01T00:00:00Z', 'type': 'event_msg',
             'payload': {'type': 'user_message', 'message': text}},
        ]
        path.write_text(''.join(json.dumps(record) + '\n' for record in records))
    else:
        path.write_text(json.dumps({'sessionId': SID, 'type': 'user', 'message': text}) + '\n')
    return path


def source_message(path, codex=False):
    records = [json.loads(line) for line in open(path)]
    return records[1]['payload']['message'] if codex else records[0]['message']


@pytest.mark.parametrize('harness', ['claude', 'codex'])
def test_concurrent_forks_keep_their_snapshot_until_delayed_consumption(tmp_path, monkeypatch, harness):
    owner = tmp_path / 'owner'
    monkeypatch.setattr(sm, 'owner_harness_home', lambda *a: str(owner))
    monkeypatch.setattr('moss.agent_secrets.owner_harness_home', lambda *a: str(owner))
    sources = [source_file(tmp_path / str(i) / 'sessions' / 'rollout.jsonl', str(i),
                           codex=harness == 'codex') for i in range(2)]
    barrier = Barrier(2)
    consumed = []

    def launch(*args, **kwargs):
        # Both preflights finish before either native CLI opens its source.
        barrier.wait(timeout=5)
        path = (owner / 'projects' / sm.cwd_to_slug(str(tmp_path)) / (args[8] + '.jsonl')
                if harness == 'claude' else kwargs['fork_source_jsonl_path'])
        consumed.append((str(path), source_message(path, harness == 'codex')))
        return {'success': True}

    monkeypatch.setattr(builtin, 'create_tmux_session', launch)
    klass = builtin.ClaudeHarness if harness == 'claude' else builtin.CodexHarness
    def fork(i):
        return klass().create_session(AgentSessionCreate(cwd=str(tmp_path), owner_user_id='bob',
            fork_session_id=SID, fork_source_session_id=SID, fork_source_jsonl_path=str(sources[i])))
    with ThreadPoolExecutor(2) as pool:
        assert all(result.success for result in pool.map(fork, range(2)))
    assert len({path for path, text in consumed}) == 2
    assert {text for path, text in consumed} == {'0', '1'}
    for path, text in consumed:
        assert not any(os.path.samefile(path, source) for source in sources)


@pytest.mark.parametrize('alias', ['hardlink', 'symlink'])
@pytest.mark.parametrize('for_fork', [False, True])
def test_production_prepare_wrapper_detaches_in_home_alias(tmp_path, monkeypatch, alias, for_fork):
    owner = tmp_path / 'owner'
    source = source_file(tmp_path / 'live' / 'sessions' / 'rollout.jsonl', 'parent', codex=True)
    target = owner / 'sessions' / 'rollout.jsonl'
    target.parent.mkdir(parents=True)
    (os.link if alias == 'hardlink' else os.symlink)(source, target)
    monkeypatch.setattr(sm, 'owner_harness_home', lambda *a: str(owner))
    monkeypatch.setattr(sm, '_sync_codex_owner_thread', lambda *a: {'success': True})
    before = source.stat().st_ino
    result = sm.prepare_codex_owner_history(SID, {'jsonlPath': str(target)}, 'bob', for_fork=for_fork)
    assert result['success']
    snapshot = result['historyPath']
    assert not os.path.samefile(snapshot, source)
    assert source.stat().st_ino == before
    assert source_message(source, codex=True) == 'parent'
    if for_fork:
        assert os.path.samefile(target, source)  # Existing live alias not replaced by fork.
    with source.open('a') as stream:
        stream.write('appended\n')
    assert 'appended' not in open(snapshot).read()


def test_fork_does_not_repoint_thread_or_replace_live_owner_rollout(tmp_path, monkeypatch):
    owner = tmp_path / 'owner'
    source = source_file(owner / 'sessions' / 'rollout.jsonl', 'live', codex=True)
    monkeypatch.setattr(sm, 'owner_harness_home', lambda *a: str(owner))
    def sync(snapshot_id, *args):
        assert snapshot_id != SID
        return {'success': True}
    monkeypatch.setattr(sm, '_sync_codex_owner_thread', sync)
    inode = source.stat().st_ino
    result = sm.prepare_codex_owner_history(SID, {'jsonlPath': str(source)}, 'bob', for_fork=True)
    assert result['success'] and result['historyPath'] != str(source)
    assert source.stat().st_ino == inode


def test_nested_codex_fork_keeps_inherited_history_and_source_unchanged(tmp_path, monkeypatch):
    owner = tmp_path / 'owner'
    monkeypatch.setattr(sm, 'owner_harness_home', lambda *a: str(owner))
    monkeypatch.setattr(sm, '_sync_codex_owner_thread', lambda *a: {'success': True})
    root = source_file(owner / 'sessions' / 'root.jsonl', 'root', codex=True)
    root_before = root.read_bytes()
    first = sm.prepare_codex_owner_history(SID, {'jsonlPath': str(root)}, 'bob', for_fork=True)
    assert first['success']

    child_id = '22345678-1234-1234-1234-123456789abc'
    child = owner / 'sessions' / 'child.jsonl'
    child.write_text(''.join(json.dumps(record) + '\n' for record in [
        {'type': 'session_meta', 'payload': {'id': child_id, 'forked_from_id': first['forkSessionId']}},
        {'timestamp': '2026-01-01T00:00:01Z', 'type': 'event_msg',
         'payload': {'type': 'user_message', 'message': 'child'}},
    ]))
    child_before = child.read_bytes()
    second = sm.prepare_codex_owner_history(child_id, {'jsonlPath': str(child)}, 'bob', for_fork=True)
    assert second['success']
    snapshot = second['historyPath']
    assert [message['content'] for message in sm.parse_codex_history(snapshot)] == ['root', 'child']
    assert json.loads(open(snapshot).readline())['payload'].get('forked_from_id') is None

    grandchild = owner / 'sessions' / 'grandchild.jsonl'
    grandchild.write_text(''.join(json.dumps(record) + '\n' for record in [
        {'type': 'session_meta', 'payload': {'id': '32345678-1234-1234-1234-123456789abc',
                                             'forked_from_id': second['forkSessionId']}},
        {'timestamp': '2026-01-01T00:00:02Z', 'type': 'event_msg',
         'payload': {'type': 'user_message', 'message': 'grandchild'}},
    ]))
    assert [message['content'] for message in sm.parse_codex_history(str(grandchild))] == [
        'root', 'child', 'grandchild']
    assert root.read_bytes() == root_before
    assert child.read_bytes() == child_before


def test_codex_native_launcher_uses_exact_snapshot_path(tmp_path, monkeypatch):
    monkeypatch.setattr(sm.shutil, 'which', lambda *a: '/bin/true')
    monkeypatch.setattr(sm, '_which_tool', lambda *a: '/bin/true')
    monkeypatch.setattr(sm, 'launch_env', lambda *a, **k: {})
    monkeypatch.setattr(sm, '_ensure_codex_project_trusted', lambda *a: None)
    monkeypatch.setattr(sm.time, 'sleep', lambda *a: None)
    monkeypatch.setattr(sm.subprocess, 'run', lambda *a, **k: __import__('subprocess').CompletedProcess(a, 0, stdout='bash\n'))
    monkeypatch.setattr(sm, '_tool_setup_parts', lambda: [])
    captured = {}
    def launcher(name, setup, cmd):
        captured['cmd'] = cmd
        return None
    monkeypatch.setattr(sm, '_write_tmux_launcher', launcher)
    snapshot = str(tmp_path / 'sessions' / 'private' / 'rollout.jsonl')
    result = sm.create_tmux_session('fork-test', str(tmp_path), agent_type='codex',
        fork_session_id=SID, fork_source_jsonl_path=snapshot)
    assert result['success']
    assert " fork '" + SID + "'" in captured['cmd']
    assert snapshot not in captured['cmd']
