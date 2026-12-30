"""Codex resets are visible before the new thread writes its first rollout."""

import json
from types import SimpleNamespace

import pytest

from moss import session_manager as sm
from moss.agent_bridge.builtin import CodexHarness


WELCOME = '>_ OpenAI Codex (v0.172.0)\n/project\nTip: Try /new.\n› Ask Codex to do anything\ngpt-6.1-sol default · /project\n'


@pytest.mark.parametrize('screen, expected', [
    (WELCOME, True),
    ('old screen\n' + WELCOME, True),
    (WELCOME.replace('› Ask', '› previous user prompt\n• previous answer\n› Ask'), False),
    (WELCOME.replace('› Ask Codex to do anything', '› /new'), False),
    ('› Ask Codex to do anything\ngpt-6.1-sol default · /project\n', False),
    ('bash: command not found\n', False),
])
def test_empty_thread_requires_a_welcome_screen_not_just_an_idle_prompt(monkeypatch, screen, expected):
    monkeypatch.setattr(sm.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0, stdout=screen))
    assert sm._codex_pane_has_empty_thread('mixed:1') is expected


@pytest.mark.parametrize('multi_window', [False, True])
def test_reset_drops_old_resume_id_until_the_new_rollout_exists(monkeypatch, tmp_path, multi_window):
    old = '42345678-1234-1234-1234-123456789abc'
    fresh = '52345678-1234-1234-1234-123456789abc'
    sibling = '62345678-1234-1234-1234-123456789abc'
    home = tmp_path / 'codex'
    root = home / 'sessions'
    root.mkdir(parents=True)

    def rollout(sid, title):
        (root / f'{sid}.jsonl').write_text(json.dumps({'type': 'session_meta', 'payload': {
            'id': sid, 'cwd': '/project', 'timestamp': '2026-12-04T00:00:00Z',
        }}) + '\n' + json.dumps({'type': 'event_msg', 'timestamp': '2026-12-04T00:00:01Z',
                                'payload': {'type': 'user_message', 'message': title}}) + '\n')

    rollout(old, 'old prompt')
    if multi_window:
        rollout(sibling, 'sibling prompt')
    (home / 'session_index.jsonl').write_text(''.join(json.dumps({'id': sid, 'thread_name': title}) + '\n'
        for sid, title in [(old, 'old prompt'), (fresh, 'new prompt'), (sibling, 'sibling prompt')]))
    for attr in ('_cache', '_cache_time', '_cache_by_id', '_unmapped_targets'):
        monkeypatch.delattr(sm.discover_codex_sessions, attr, raising=False)
    monkeypatch.setattr(sm, '_codex_session_dirs', lambda: [str(root)])
    monkeypatch.setattr(sm, '_codex_thread_models', lambda: {})
    monkeypatch.setattr(sm, '_agent_types_by_tty', lambda: {})
    monkeypatch.setattr(sm, '_process_tree_pids', lambda pid: [])
    monkeypatch.setattr(sm, '_process_start_epoch', lambda pid: 0)
    monkeypatch.setattr(sm, '_codex_home_of_pane', lambda pid: str(home))
    # Starting with codex resume OLD keeps OLD in argv after /new.
    monkeypatch.setattr(sm, '_codex_resume_session_id_from_pid', lambda pid: old if pid == 100 else sibling)
    monkeypatch.setattr(sm, '_codex_model_from_tmux_footer', lambda target: None)
    monkeypatch.setattr(sm, 'codex_status', lambda path: None)
    target = 'mixed:0' if multi_window else 'mixed'
    screens = {target: WELCOME, 'mixed:1': WELCOME.replace('› Ask', '› sibling prompt\n• answer\n› Ask').replace('· /project', '· /project · sibling prompt')}

    def run(args, **kwargs):
        if args[:2] == ['tmux', 'list-sessions']:
            return SimpleNamespace(returncode=0, stdout=f'mixed\t100\t200\tcodex\t{old}\t\t\n')
        if args[:3] == ['tmux', 'list-panes', '-a']:
            panes = ['mixed\tcodex\t/project\t/dev/pts/100\t100\t0']
            if multi_window:
                panes.append('mixed\tcodex\t/project\t/dev/pts/101\t101\t1')
            return SimpleNamespace(returncode=0, stdout='\n'.join(panes))
        if args[:2] == ['tmux', 'capture-pane']:
            pane = args[args.index('-t') + 1] if '-t' in args else args[args.index('-pt') + 1]
            return SimpleNamespace(returncode=0, stdout=screens.get(pane, ''))
        if args[:2] == ['tmux', 'set-environment']:
            return SimpleNamespace(returncode=0, stdout='')
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, 'run', run)
    discovered = {s['sessionId']: s for s in sm.discover_codex_sessions(force_refresh=True)}
    assert discovered[old]['alive'] is False
    assert sm.discover_codex_sessions._unmapped_targets == {target: '/project'}
    if multi_window:
        assert discovered[sibling]['alive'] is True
        assert discovered[sibling]['inTmux'] == 'mixed:1'
    monkeypatch.setattr('moss.agent_bridge.builtin.list_tmux_sessions', lambda: [])
    harness = CodexHarness()
    pending = harness.get_session('tmux:' + target)
    assert pending and pending.alive and pending.raw['pendingThread']
    history = harness.get_history('tmux:' + target)
    assert history.messages == []
    assert history.session_id == 'tmux:' + target
    assert len([s for s in harness.discover_sessions() if s.session_id == 'tmux:' + target]) == 1

    # The first real turn writes the new UUID. Its footer beats stale resume argv.
    rollout(fresh, 'new prompt')
    screens[target] = WELCOME.replace('› Ask', '› new prompt\n• new answer\n› Ask').replace('· /project', '· /project · new prompt')
    discovered = {s['sessionId']: s for s in sm.discover_codex_sessions(force_refresh=True)}
    assert discovered[fresh]['alive'] is True
    assert discovered[fresh]['inTmux'] == target
    assert discovered[old]['alive'] is False
    assert sm.discover_codex_sessions._unmapped_targets == {}
