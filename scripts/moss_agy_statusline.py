#!/usr/bin/env python3
"""Capture the native agy conversation identity from its statusLine payload."""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path


def process_identity(pid):
    try:
        stat = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        executable = Path(os.fsdecode(args[0])).name if args else ''
        return int(stat[1]), stat[19], executable in ('agy', 'agy.exe')
    except (OSError, ValueError, IndexError):
        return 0, '', False


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(path.name + f'.{os.getpid()}.tmp')
    try:
        with open(temp, 'x', encoding='utf-8') as f:
            os.chmod(temp, 0o600)
            json.dump(value, f, ensure_ascii=False)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def capture(payload):
    if not isinstance(payload, dict):
        return
    pane = os.environ.get('TMUX_PANE', '')
    if not re.fullmatch(r'%\d+', pane):
        return
    pid, start = os.getppid(), ''
    for _ in range(12):
        parent, start, native = process_identity(pid)
        if native:
            break
        if parent <= 1:
            return
        pid = parent
    else:
        return
    keys = ('conversation_id', 'conversation_title', 'transcript_path', 'cwd', 'model',
            'context_window', 'agent_state', 'tool_confirmation_pending')
    state = {k: payload[k] for k in keys if k in payload}
    state.update({'conversation_id': str(payload.get('conversation_id') or payload.get('session_id') or ''),
                  'pid': pid, 'process_start': start, 'paneId': pane,
                  'updatedAt': datetime.now(timezone.utc).isoformat(),
                  'ownerUserId': os.environ.get('CC_OWNER_USER_ID', ''),
                  'ownerUsername': os.environ.get('CC_OWNER_USERNAME', '')})
    sid = state['conversation_id']
    if sid and not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', sid):
        return
    if sid:
        suffix = Path('brain') / sid / '.system_generated/logs/transcript.jsonl'
        gemini = Path.home() / '.gemini'
        reported = str(state.get('transcript_path') or '')
        # AGY 1.5.25 reports the legacy antigravity path in statusLine even
        # though the CLI exports beneath antigravity-cli. Use the exact native
        # UUID and child HOME, including before the transcript is first written.
        if not reported or (reported == str(gemini / 'antigravity' / suffix)
                            and not Path(reported).is_file()):
            state['transcript_path'] = str(gemini / 'antigravity-cli' / suffix)
    root = Path(os.path.expanduser(os.environ.get('MOSS_HOME', '~/.moss'))) / 'agy'
    atomic_json(root / 'panes' / (pane[1:] + '.json'), state)
    if sid:
        atomic_json(root / 'sessions' / (sid + '.json'), state)


def main():
    try:
        payload = json.load(sys.stdin)
        capture(payload)
        model = payload.get('model') or {}
        print('MOSS · ' + str(model.get('display_name') or model.get('id') or 'Antigravity')
              + ' · ' + str(payload.get('agent_state') or 'idle'))
    except (OSError, ValueError, TypeError, AttributeError):
        print('MOSS · Antigravity')


if __name__ == '__main__':
    main()
