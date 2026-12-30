"""Codex must bind to its window even when its tmux also contains Claude."""

from types import SimpleNamespace
import json

import pytest

from moss import session_manager as sm


@pytest.mark.parametrize('commands, expected', [
    (['claude', 'codex'], {'mixed:1'}),
    (['bash', 'codex', 'codex'], {'mixed:1', 'mixed:2'}),
])
def test_unregistered_codex_windows_keep_exact_targets(monkeypatch, commands, expected):
    for attr in ('_cache', '_cache_time', '_cache_by_id', '_unmapped_targets'):
        monkeypatch.delattr(sm.discover_codex_sessions, attr, raising=False)
    monkeypatch.setattr(sm, '_codex_session_dirs', lambda: [])
    monkeypatch.setattr(sm, '_agent_types_by_tty', lambda: {})
    monkeypatch.setattr(sm, '_codex_thread_models', lambda: {})
    monkeypatch.setattr(sm, '_process_tree_pids', lambda pid: [])
    monkeypatch.setattr(sm, '_process_start_epoch', lambda pid: 0)
    monkeypatch.setattr(sm, '_codex_id_from_footer', lambda *args: None)
    monkeypatch.setattr(sm, '_codex_resume_session_id_from_pid', lambda pid: None)

    def run(args, **kwargs):
        if args[:2] == ['tmux', 'list-sessions']:
            return SimpleNamespace(returncode=0, stdout='mixed\t100\t200\tclaude\t\t\tparent\n')
        if args[:3] == ['tmux', 'list-panes', '-a']:
            return SimpleNamespace(returncode=0, stdout='\n'.join(
                f'mixed\t{command}\t/project\t/dev/pts/{i}\t{100+i}\t{i}'
                for i, command in enumerate(commands)))
        if args[:2] == ['tmux', 'capture-pane']:
            return SimpleNamespace(returncode=0, stdout='')
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, 'run', run)
    assert sm.discover_codex_sessions(force_refresh=True) == []
    assert set(sm.discover_codex_sessions._unmapped_targets) == expected


@pytest.mark.parametrize('codex_command', ['codex', 'node'])
def test_stale_root_marker_is_not_live_when_codex_runs_in_another_window(monkeypatch, tmp_path, codex_command):
    old_sid = '12345678-1234-1234-1234-123456789abc'
    new_sid = '22345678-1234-1234-1234-123456789abc'
    sessions_root = tmp_path / 'codex' / 'sessions'
    sessions_root.mkdir(parents=True)
    for sid in (old_sid, new_sid):
        (sessions_root / f'{sid}.jsonl').write_text('\n'.join([
            json.dumps({'type': 'session_meta', 'payload': {
                'id': sid, 'cwd': '/shared', 'timestamp': '2026-12-01T00:00:00Z'}}),
            json.dumps({'type': 'event_msg', 'timestamp': '2026-12-01T00:00:01Z',
                        'payload': {'type': 'user_message', 'message': 'old prompt'}}),
        ]) + '\n')
    for attr in ('_cache', '_cache_time', '_cache_by_id', '_unmapped_targets'):
        monkeypatch.delattr(sm.discover_codex_sessions, attr, raising=False)
    monkeypatch.setattr(sm, '_codex_session_dirs', lambda: [str(sessions_root)])
    monkeypatch.setattr(sm, '_agent_types_by_tty', lambda: {'pts/101': 'codex'})
    monkeypatch.setattr(sm, '_codex_thread_models', lambda: {})
    monkeypatch.setattr(sm, '_process_tree_pids', lambda pid: [])
    monkeypatch.setattr(sm, '_process_start_epoch', lambda pid: 0)
    monkeypatch.setattr(sm, '_codex_id_from_footer', lambda *args: new_sid)
    monkeypatch.setattr(sm, '_codex_model_from_tmux_footer', lambda *args: None)
    monkeypatch.setattr(sm, '_codex_resume_session_id_from_pid', lambda pid: new_sid if pid == 101 else None)
    monkeypatch.setattr(sm, 'codex_status', lambda path: None)

    def run(args, **kwargs):
        if args[:2] == ['tmux', 'list-sessions']:
            return SimpleNamespace(returncode=0, stdout=f'monitor\t100\t200\tcodex\t{old_sid}\t\t\n')
        if args[:3] == ['tmux', 'list-panes', '-a']:
            return SimpleNamespace(returncode=0, stdout='\n'.join(
                f'monitor\t{command}\t/shared\t/dev/pts/{100+i}\t{100+i}\t{i}'
                for i, command in enumerate(['bash', codex_command, 'python3.12'])))
        if args[:2] == ['tmux', 'capture-pane']:
            return SimpleNamespace(returncode=0, stdout='')
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, 'run', run)
    sessions = {s['sessionId']: s for s in sm.discover_codex_sessions(force_refresh=True)}
    assert sessions[new_sid]['inTmux'] == 'monitor:1'
    assert sessions[new_sid]['alive'] is True
    assert sessions[old_sid]['alive'] is False
    assert sessions[old_sid]['status'] == 'history_only'
    assert sm.discover_codex_sessions._unmapped_targets == {}


@pytest.mark.parametrize('commands', [['bash'], ['bash', 'python3.12']])
def test_stale_codex_environment_cannot_attach_a_history_to_a_shell(monkeypatch, tmp_path, commands):
    sid = '32345678-1234-1234-1234-123456789abc'
    sessions_root = tmp_path / 'codex' / 'sessions'
    sessions_root.mkdir(parents=True)
    (sessions_root / 'old.jsonl').write_text('\n'.join([
        json.dumps({'type': 'session_meta', 'payload': {
            'id': sid, 'cwd': '/shared', 'timestamp': '1970-01-01T00:01:40Z'}}),
        json.dumps({'type': 'event_msg', 'timestamp': '1970-01-01T00:03:20Z',
                    'payload': {'type': 'user_message', 'message': 'old prompt'}}),
    ]) + '\n')
    for attr in ('_cache', '_cache_time', '_cache_by_id', '_unmapped_targets'):
        monkeypatch.delattr(sm.discover_codex_sessions, attr, raising=False)
    monkeypatch.setattr(sm, '_codex_session_dirs', lambda: [str(sessions_root)])
    monkeypatch.setattr(sm, '_agent_types_by_tty', lambda: {})
    monkeypatch.setattr(sm, '_codex_thread_models', lambda: {})
    monkeypatch.setattr(sm, '_process_tree_pids', lambda pid: [])
    monkeypatch.setattr(sm, '_codex_id_from_footer', lambda *args: None)
    monkeypatch.setattr(sm, '_codex_model_from_tmux_footer', lambda *args: None)
    monkeypatch.setattr(sm, '_codex_resume_session_id_from_pid', lambda pid: None)

    def run(args, **kwargs):
        if args[:2] == ['tmux', 'list-sessions']:
            return SimpleNamespace(returncode=0, stdout='monitor\t100\t200\tcodex\t\t\t\n')
        if args[:3] == ['tmux', 'list-panes', '-a']:
            return SimpleNamespace(returncode=0, stdout='\n'.join(
                f'monitor\t{command}\t/shared\t/dev/pts/{i}\t{100+i}\t{i}'
                for i, command in enumerate(commands)))
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, 'run', run)
    sessions = sm.discover_codex_sessions(force_refresh=True)
    assert len(sessions) == 1
    assert sessions[0]['sessionId'] == sid
    assert sessions[0]['inTmux'] is None
    assert sessions[0]['alive'] is False
    assert sm.discover_codex_sessions._unmapped_targets == {}
