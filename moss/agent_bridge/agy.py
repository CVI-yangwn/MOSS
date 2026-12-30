"""Antigravity CLI adapter using native transcripts and exact tmux panes.

MOSS's session-only statusLine command reports the conversation selected by
agy itself. Directory names, activity times and window labels never identify
a conversation. Uninstrumented native panes remain pending until an exact
transcript file descriptor is available.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .base import (AgentCapabilities, AgentSession, AgentSessionCreate,
                   AgentSessionHistory, AgentSessionStatus, HarnessResult)

_UUID = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_PANE = re.compile(r"^%\d+$")
_ANSI_RE = re.compile(r'\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-9;?]*[ -/]*[@-~]|[()][A-Z0-9])')
_TRUNCATED_MARKER_RE = re.compile(r'<truncated\s+\d+\s+bytes>', re.I)
_TRANSCRIPT_CACHE: dict[tuple, list[dict]] = {}
_TRANSCRIPT_CACHE_MAX = 128


def _strip_ansi(text: str) -> str:
    if not text or ('\x1b' not in text and '\r' not in text):
        return text
    cleaned = _ANSI_RE.sub('', text)
    return cleaned.replace('\r\n', '\n').replace('\r', '')


def state_root() -> Path:
    return Path(os.path.expanduser(os.environ.get('MOSS_HOME', '~/.moss'))) / 'agy'


def process_start(pid: int) -> str:
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return ''


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _process_env(pid: int) -> dict[str, str]:
    try:
        rows = Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
        return {k.decode(errors='replace'): v.decode(errors='replace')
                for row in rows if b'=' in row for k, v in [row.split(b'=', 1)]}
    except OSError:
        return {}


_process_tree_pids = None
_is_agent_process = None


def _live_panes() -> list[dict]:
    from .. import session_manager as _sm
    proc_tree = _process_tree_pids or _sm._process_tree_pids
    is_agent = _is_agent_process or _sm._is_agent_process
    fmt = '#{session_name}\t#{window_index}\t#{window_id}\t#{pane_id}\t#{pane_pid}\t#{pane_current_path}'
    try:
        result = subprocess.run(['tmux', 'list-panes', '-a', '-F', fmt],
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    panes = []
    for line in result.stdout.splitlines() if result.returncode == 0 else []:
        fields = line.split('\t', 5)
        if len(fields) != 6 or not fields[4].isdigit() or not _PANE.fullmatch(fields[3]):
            continue
        name, index, window, pane, root_pid, cwd = fields
        tree_pids = proc_tree(int(root_pid))
        pids = [pid for pid in tree_pids if is_agent(pid, 'agy')]
        # AGY can briefly keep the previous native process while its TUI
        # hands off to a helper. The pane remains the stable terminal target;
        # losing it during that handoff made Remote disappear. Prefer a
        # process that owns the selected conversation's native file descriptor,
        # then fall back to the newest AGY process in this pane.
        if pids:
            def identity_score(pid: int) -> tuple[int, int]:
                evidence = 0
                try:
                    for fd in Path(f'/proc/{pid}/fd').iterdir():
                        try:
                            target = str(fd.readlink())
                        except OSError:
                            continue
                        if '/presence/' in target or '/transcript.jsonl' in target:
                            evidence = max(evidence, 2)
                        elif '/conversations/' in target:
                            evidence = max(evidence, 1)
                except OSError:
                    pass
                try:
                    start = int(Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19])
                except (OSError, IndexError, ValueError):
                    start = 0
                return evidence, start
            selected_pid = max(pids, key=identity_score)
            panes.append({'name': name, 'index': index, 'windowId': window,
                          'paneId': pane, 'pid': selected_pid, 'treePids': tree_pids, 'cwd': cwd})
    return panes


def _fd_state(pane: dict) -> dict:
    """Resolve identity only from exact native presence, transcript or database FDs."""
    candidates = {}
    presence = {}
    scan_pids = [pane['pid']]
    for extra_pid in pane.get('treePids') or ():
        if extra_pid != pane['pid']:
            scan_pids.append(extra_pid)
    for pid in scan_pids:
        try:
            paths = Path(f"/proc/{pid}/fd").iterdir()
            for fd in paths:
                try:
                    path = str(fd.readlink())
                except OSError:
                    continue
                # AGY keeps old SQLite handles open after /clear and /resume.
                # Its presence lock belongs only to the selected conversation.
                active = re.search(r'/(antigravity(?:-cli)?)/presence/([0-9a-fA-F-]{36})\.lock$', path)
                if active and _UUID.fullmatch(active[2]):
                    native_root = Path(path).parent.parent
                    presence[active[2]] = str(native_root / 'brain' / active[2] / '.system_generated/logs/transcript.jsonl')
                match = re.search(r'/brain/([0-9a-fA-F-]{36})/\.system_generated/logs/transcript\.jsonl$', path)
                if match and _UUID.fullmatch(match[1]):
                    candidates[match[1]] = path
                database = re.search(r'/(antigravity(?:-cli)?)/conversations/([0-9a-fA-F-]{36})\.db(?:-wal|-shm)?$', path)
                if database and _UUID.fullmatch(database[2]):
                    root = Path(path).parent.parent
                    candidates.setdefault(database[2], str(root / 'brain' / database[2] / '.system_generated/logs/transcript.jsonl'))
        except OSError:
            pass
    if presence:
        candidates = presence
    if len(candidates) != 1:
        return {}
    sid, path = next(iter(candidates.items()))
    return {'conversation_id': sid, 'transcript_path': path}


def _pane_state(pane: dict) -> dict:
    state = _read_json(state_root() / 'panes' / (pane['paneId'][1:] + '.json'))
    valid = (state.get('pid') == pane['pid']
             and state.get('process_start') == process_start(pane['pid'])
             and state.get('paneId') == pane['paneId'])
    native = _fd_state(pane)
    if native:
        if valid and state.get('conversation_id') == native['conversation_id']:
            return {**state, **native}
        # /statusline can disable the callback. Verify identity independently;
        # a saved callback from this same PID is not proof of the current UUID.
        archived = _read_json(state_root() / 'sessions' / (native['conversation_id'] + '.json'))
        try:
            activity = datetime.fromtimestamp(Path(native['transcript_path']).stat().st_mtime, timezone.utc).isoformat()
        except OSError:
            activity = archived.get('updatedAt') or datetime.now(timezone.utc).isoformat()
        return {**archived, **native, 'cwd': pane['cwd'], 'agent_state': 'idle',
                'tool_confirmation_pending': False,
                'updatedAt': activity}
    # No exact native evidence: only a pending callback is safe to keep.
    return state if valid and not state.get('conversation_id') else {}


def _remember_session(state: dict) -> None:
    """Keep exact FD-discovered history readable after the pane switches away."""
    sid = str(state.get('conversation_id') or '')
    if not _UUID.fullmatch(sid):
        return
    path = state_root() / 'sessions' / (sid + '.json')
    if path.exists():
        existing = _read_json(path)
        if (existing.get('updatedAt') == state.get('updatedAt')
                and existing.get('transcript_path') == state.get('transcript_path')
                and existing.get('conversation_title') == state.get('conversation_title')):
            return
        state = {**existing, **{k: v for k, v in state.items() if v not in (None, '')}}
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, filename = tempfile.mkstemp(prefix=sid + '.', suffix='.tmp', dir=path.parent)
        temp = Path(filename)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(state, stream, ensure_ascii=False)
        os.replace(temp, path)
    except (OSError, ValueError):
        pass
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def discover_skills(session: AgentSession) -> list[dict]:
    """List only native skills from this authorized conversation's HOME."""
    from ..sessions.skills import _parse_skill_frontmatter
    env = _process_env(session.raw.get('pid', 0)) if session.alive else {}
    home = env.get('HOME')
    if not home:
        path = str(session.raw.get('jsonlPath') or '')
        match = re.match(r'^(.*)/\.gemini/antigravity(?:-cli)?/brain/[0-9a-fA-F-]{36}/', path)
        home = match[1] if match else ''
    folders = [Path(session.cwd) / '.agents/skills'] if session.cwd else []
    if home:
        gemini = Path(home) / '.gemini'
        folders += [gemini / 'antigravity-cli/skills', gemini / 'skills',
                    gemini / 'antigravity-cli/builtin/skills',
                    gemini / 'antigravity-cli/builtin/contrib/skills']
    result, seen = [], set()
    for folder in folders:
        try:
            children = sorted(folder.iterdir())
        except OSError:
            continue
        for child in children:
            file = child / 'SKILL.md'
            if not file.is_file():
                continue
            meta = _parse_skill_frontmatter(str(file)) or {}
            name = str(meta.get('name') or child.name)
            if name in seen or not re.fullmatch(r'[A-Za-z0-9][\w-]*', name):
                continue
            if str(meta.get('user-invocable', '')).lower() == 'false':
                continue
            seen.add(name)
            result.append({'name': name, 'cmd': '/' + name,
                           'desc': meta.get('description', ''), 'type': 'skill'})
    return result


def _pb_fields(buf: bytes):
    """Minimal zero-dependency protobuf wire-format scanner."""
    i, n = 0, len(buf)
    while i < n:
        tag = shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return
        fnum, wtype = tag >> 3, tag & 7
        if fnum <= 0:
            return
        if wtype == 0:
            val = shift = 0
            while i < n:
                b = buf[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return
            yield fnum, wtype, val
        elif wtype == 2:
            ln = shift = 0
            while i < n:
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return
            if ln < 0 or i + ln > n:
                return
            yield fnum, wtype, buf[i:i + ln]
            i += ln
        elif wtype == 1:
            if i + 8 > n:
                return
            yield fnum, wtype, buf[i:i + 8]
            i += 8
        elif wtype == 5:
            if i + 4 > n:
                return
            yield fnum, wtype, buf[i:i + 4]
            i += 4
        else:
            return


def _pb_str(raw: bytes) -> str:
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('utf-8', errors='replace')


def _conversation_db_path(transcript_path: str, sid: str) -> Path | None:
    """Resolve the native SQLite conversation DB next to a brain/<sid>/... transcript."""
    if not transcript_path or not _UUID.fullmatch(sid or ''):
        return None
    match = re.match(r'^(.*)/brain/([0-9a-fA-F-]{36})/', transcript_path)
    if not match or match[2].lower() != sid.lower():
        return None
    db = Path(match[1]) / 'conversations' / f'{match[2]}.db'
    return db if db.is_file() else None


def _decode_db_step(idx: int, step_type: int, payload: bytes | bytearray | memoryview | None) -> dict | None:
    """Decode an Agy SQLite ``steps.step_payload`` protobuf into the transcript step shape."""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        return None
    top = list(_pb_fields(bytes(payload)))
    created_at = None
    err = ''
    for fn, wt, val in top:
        if fn == 5 and wt == 2:
            for sfn, swt, sval in _pb_fields(val):
                if sfn == 1 and swt == 2:
                    for tfn, twt, tval in _pb_fields(sval):
                        if tfn == 1 and twt == 0 and tval > 1_000_000_000:
                            created_at = datetime.fromtimestamp(tval, timezone.utc).isoformat()
                            break
        elif fn == 31 and wt == 2:
            for sfn, swt, sval in _pb_fields(val):
                if sfn == 2 and swt == 2:
                    err = _pb_str(sval).strip()

    if step_type == 14:  # USER_INPUT
        for fn, wt, val in top:
            if fn == 19 and wt == 2:
                for sfn, swt, sval in _pb_fields(val):
                    if sfn == 2 and swt == 2:
                        return {
                            'step_index': idx,
                            'type': 'USER_INPUT',
                            'source': 'USER_EXPLICIT',
                            'content': _pb_str(sval),
                            'created_at': created_at,
                        }
        return None

    if step_type == 15:  # PLANNER_RESPONSE
        resp, mod_resp, thinking, calls = '', '', '', []
        for fn, wt, val in top:
            if fn == 20 and wt == 2:
                for sfn, swt, sval in _pb_fields(val):
                    if sfn == 1 and swt == 2:
                        resp = _pb_str(sval)
                    elif sfn == 8 and swt == 2:
                        mod_resp = _pb_str(sval)
                    elif sfn == 3 and swt == 2:
                        thinking = _pb_str(sval)
                    elif sfn == 7 and swt == 2:
                        cname, cargs_raw = '', ''
                        for tfn, twt, tval in _pb_fields(sval):
                            if tfn == 2 and twt == 2:
                                cname = _pb_str(tval)
                            elif tfn == 3 and twt == 2:
                                cargs_raw = _pb_str(tval)
                        if cname:
                            args_obj: dict | str = {}
                            if cargs_raw:
                                try:
                                    parsed_args = json.loads(cargs_raw)
                                    args_obj = parsed_args if isinstance(parsed_args, dict) else {'raw': cargs_raw}
                                except ValueError:
                                    args_obj = {'raw': cargs_raw}
                            calls.append({'name': cname, 'args': args_obj})
        return {
            'step_index': idx,
            'type': 'PLANNER_RESPONSE',
            'content': mod_resp or resp,
            'thinking': thinking,
            'tool_calls': calls,
            'error': err,
            'created_at': created_at,
        }

    if step_type == 17:  # ERROR_MESSAGE
        msg_text = err
        for fn, wt, val in top:
            if fn == 24 and wt == 2:
                for sfn, swt, sval in _pb_fields(val):
                    if sfn == 3 and swt == 2:
                        inner_text = ''
                        for tfn, twt, tval in _pb_fields(sval):
                            if tfn == 2 and twt == 2:
                                inner_text = _pb_str(tval).strip()
                                break
                        msg_text = inner_text or _pb_str(sval).strip()
        return {
            'step_index': idx,
            'type': 'ERROR_MESSAGE',
            'error': msg_text,
            'created_at': created_at,
        }

    if step_type == 132:  # GENERIC
        out = ''
        for fn, wt, val in top:
            if fn == 140 and wt == 2:
                for sfn, swt, sval in _pb_fields(val):
                    if sfn == 2 and swt == 2:
                        for tfn, twt, tval in _pb_fields(sval):
                            if tfn == 1 and twt == 2:
                                out = _pb_str(tval)
                                break
        return {
            'step_index': idx,
            'type': 'GENERIC',
            'content': out,
            'error': err,
            'created_at': created_at,
        }

    return None


def _read_db_steps(db_path: Path | None) -> dict[int, dict]:
    """Read untruncated steps from Agy's native SQLite conversation database."""
    if not db_path or not db_path.is_file():
        return {}
    steps: dict[int, dict] = {}
    con = None
    try:
        con = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=1.0)
        for idx, step_type, payload in con.execute(
            'SELECT idx, step_type, step_payload FROM steps ORDER BY idx ASC'
        ):
            decoded = _decode_db_step(int(idx), int(step_type), payload)
            if decoded is not None:
                steps[int(idx)] = decoded
    except sqlite3.Error:
        return {}
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
    return steps


def _stat_sig(p: Path | None) -> tuple[int, int]:
    if not p:
        return (0, 0)
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def _record_messages(path: str, sid: str) -> list[dict]:
    """Read agy's message transcript, hydrating truncated/missing steps from native SQLite."""
    messages = []
    native_steps = {}
    step_tools = {}
    parallel_window_end = -1

    def update_step(identity, message):
        if identity in native_steps:
            messages[native_steps[identity]] = message
        else:
            native_steps[identity] = len(messages)
            messages.append(message)

    if not path:
        return messages
    incarnation = re.search(r'/brain/([0-9a-fA-F-]{36})/', path)
    if incarnation and incarnation[1].lower() != sid.lower():
        return messages
    tr_path = Path(path)
    db_path = _conversation_db_path(path, sid)
    tr_exists = tr_path.is_file()
    if not tr_exists and not db_path:
        return messages

    wal_path = Path(str(db_path) + '-wal') if db_path else None
    cache_key = (path, sid, _stat_sig(tr_path), _stat_sig(db_path), _stat_sig(wal_path))
    cached = _TRANSCRIPT_CACHE.get(cache_key)
    if cached is not None:
        return [dict(m) for m in cached]

    raw_rows: list[tuple[int, str, dict]] = []
    if tr_exists:
        try:
            with open(path, encoding='utf-8') as source:
                for line_no, line in enumerate(source):
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue  # The writer may still be appending the final row.
                    if not isinstance(row, dict):
                        continue
                    declared = row.get('conversation_id') or row.get('sessionId') or row.get('session_id')
                    if declared and str(declared) != sid:
                        return []  # A different transcript must never enter this Chat.
                    raw_rows.append((line_no, line, row))
        except OSError:
            if not db_path:
                return messages

    # Agy's transcript.jsonl caps long fields (~2.5-3KB with `<truncated N bytes>`)
    # and can omit earlier or not-yet-flushed steps. Hydrate from conversations/<sid>.db
    # when present so Chat never loses middle content or whole turns.
    db_steps = _read_db_steps(db_path) if db_path else {}
    if db_steps:
        has_native_steps = (not raw_rows) or any('step_index' in r and r.get('type') for _, _, r in raw_rows)
        if has_native_steps:
            seen_step_indices: set[int] = set()
            hydrated_rows: list[tuple[int, str, dict]] = []
            for line_no, line, row in raw_rows:
                si = row.get('step_index')
                if isinstance(si, int):
                    seen_step_indices.add(si)
                    db_row = db_steps.get(si)
                    if db_row:
                        trunc_fields = set(row.get('truncated_fields') or ())
                        row_content = str(row.get('content') or '')
                        row_thinking = str(row.get('thinking') or '')
                        patched = dict(row)
                        if db_row.get('content') and (
                            'content' in trunc_fields
                            or bool(_TRUNCATED_MARKER_RE.search(row_content))
                            or (not row_content and db_row.get('type') == 'PLANNER_RESPONSE')
                        ):
                            patched['content'] = db_row['content']
                        if db_row.get('thinking') and (
                            'thinking' in trunc_fields
                            or bool(_TRUNCATED_MARKER_RE.search(row_thinking))
                        ):
                            patched['thinking'] = db_row['thinking']
                        if db_row.get('error') and not patched.get('error'):
                            patched['error'] = db_row['error']
                        row = patched
                hydrated_rows.append((line_no, line, row))
            missing = [
                (-1, '', db_steps[idx])
                for idx in sorted(db_steps)
                if idx not in seen_step_indices
            ]
            if missing:
                combined = hydrated_rows + missing
                combined.sort(key=lambda item: (
                    item[2].get('step_index') if isinstance(item[2].get('step_index'), int) else 10**9,
                    item[0],
                ))
                raw_rows = combined
            else:
                raw_rows = hydrated_rows

    for line_no, line, row in raw_rows:
        # Antigravity's native export is step JSONL, not an Anthropic
        # message envelope. A step keeps its identity while text updates.
        native_type = str(row.get('type') or '').upper()
        if 'step_index' in row and native_type:
            native_role = {'USER_INPUT': 'user', 'AGENT_RESPONSE': 'assistant',
                           'PLANNER_RESPONSE': 'assistant', 'ASSISTANT_RESPONSE': 'assistant',
                           'ERROR_MESSAGE': 'assistant'}.get(native_type)
            content = row.get('content') or ''
            if not isinstance(content, str):
                content = json.dumps(content, ensure_ascii=False)
            content = _strip_ansi(content)
            error_text = _strip_ansi(str(row.get('error') or '').strip())
            identity = f"agy:{sid}:step:{row['step_index']}"
            stamp = row.get('created_at') or row.get('timestamp')
            if native_type == 'CHECKPOINT':
                if content.strip():
                    headline = '🗜️ 上下文已压缩（Agy Checkpoint）'
                    update_step(identity, {
                        'role': 'assistant',
                        'content': headline,
                        'parts': [
                            {'type': 'text', 'text': headline},
                            {'type': 'thinking', 'text': content},
                        ],
                        'uuid': identity,
                        'timestamp': stamp,
                        'isCompactionSummary': True,
                    })
                continue
            if native_type == 'USER_INPUT':
                request = re.search(r'<USER_REQUEST>\s*([\s\S]*?)\s*</USER_REQUEST>', content)
                if request:
                    content = request[1]
                elif row.get('source') not in (None, '', 'USER_EXPLICIT'):
                    continue
            if native_role:
                if error_text:
                    err_line = f"⚠️ {error_text}"
                    content = f"{content}\n\n{err_line}".strip() if content.strip() else err_line
                msg = {'role': native_role, 'content': content, 'uuid': identity, 'timestamp': stamp}
                calls = row.get('tool_calls') or []
                thinking = _strip_ansi(str(row.get('thinking') or '').strip())
                if native_role == 'assistant' and ((isinstance(calls, list) and calls) or thinking):
                    parts = []
                    if thinking:
                        parts.append({'type': 'thinking', 'text': thinking})
                    if content:
                        parts.append({'type': 'text', 'text': content})
                    ids = []
                    aliases = {'run_command': 'Bash', 'view_file': 'Read', 'read_file': 'Read',
                               'write_to_file': 'Write', 'write_file': 'Write',
                               'replace_file_content': 'Edit', 'edit_file': 'Edit',
                               'multi_replace_file_content': 'MultiEdit',
                               'grep_search': 'Grep', 'find_by_name': 'Glob'}
                    for index, call in enumerate(calls if isinstance(calls, list) else []):
                        if not isinstance(call, dict) or not call.get('name'):
                            continue
                        args = call.get('args') or {}
                        if isinstance(args, dict):
                            decoded = {}
                            for key, value in args.items():
                                try:
                                    decoded[key] = json.loads(value) if isinstance(value, str) else value
                                except (ValueError, TypeError):
                                    decoded[key] = value
                            args = decoded
                        tool_id = identity + f':tool:{index}'
                        ids.append(tool_id)
                        parts.append({'type': 'tool_use', 'id': tool_id,
                                      'name': aliases.get(call['name'], call['name']),
                                      'inputSummary': json.dumps(args, ensure_ascii=False)})
                    msg['parts'] = parts
                    if ids:
                        step_tools[row['step_index']] = ids
                        if isinstance(row['step_index'], int) and len(ids) > 1:
                            parallel_window_end = row['step_index'] + len(ids)
                if not content and not msg.get('parts'):
                    continue
                update_step(identity, msg)
                continue
            step_idx = row['step_index'] if isinstance(row['step_index'], int) else None
            previous = step_tools.get(step_idx - 1, []) if step_idx is not None else []
            in_parallel_batch = step_idx is not None and (len(previous) > 1 or step_idx <= parallel_window_end)
            tool_out = content or (f"⚠️ {error_text}" if error_text else '')
            if native_type == 'GENERIC' and tool_out and in_parallel_batch:
                update_step(identity, {'role': 'assistant', 'uuid': identity,
                                       'timestamp': stamp, 'content': tool_out,
                                       'isToolOutput': True})
                continue
            if native_type == 'GENERIC' and tool_out and len(previous) == 1:
                # The native export puts one tool's result immediately
                # after its planner call. Parallel calls have no exported
                # correlation ID; never invent an association for them.
                update_step(identity, {'role': 'tool_result', 'uuid': identity, 'timestamp': stamp,
                                       'toolUseId': previous[0], 'content': tool_out})
                continue
            names = {'RUN_COMMAND': 'Bash', 'VIEW_FILE': 'Read', 'READ_FILE': 'Read',
                     'WRITE_TO_FILE': 'Write', 'WRITE_FILE': 'Write',
                     'REPLACE_FILE_CONTENT': 'Edit', 'EDIT_FILE': 'Edit',
                     'MULTI_REPLACE_FILE_CONTENT': 'MultiEdit', 'GREP_SEARCH': 'Grep',
                     'FIND_BY_NAME': 'Glob'}
            if native_type in names and content:
                tool_id = identity + ':tool'
                update_step(identity, {'role': 'assistant', 'uuid': identity, 'timestamp': stamp,
                                       'parts': [{'type': 'tool_use', 'id': tool_id, 'name': names[native_type], 'inputSummary': content}]})
                continue
            continue  # Internal checkpoints and metadata are not messages.
        raw_msg = row.get('message')
        payload = raw_msg if isinstance(raw_msg, dict) else row
        role = payload.get('role') or row.get('type')
        if role not in ('user', 'assistant', 'tool', 'tool_result'):
            continue
        content = payload.get('content', '')
        stamp = row.get('timestamp') or payload.get('timestamp')
        identity = str(row.get('uuid') or row.get('id') or hashlib.sha256(
            f'{sid}:{line_no}:{line}'.encode()).hexdigest()[:24])
        msg = {'role': role, 'uuid': identity, 'timestamp': stamp}
        if isinstance(content, str):
            msg['content'] = _strip_ansi(content)
        elif isinstance(content, list):
            parts, texts, images = [], [], []
            for block in content:
                if not isinstance(block, dict):
                    continue
                kind = block.get('type')
                if kind == 'text':
                    text = _strip_ansi(str(block.get('text') or ''))
                    parts.append({'type': 'text', 'text': text})
                    texts.append(text)
                elif kind in ('thinking', 'reasoning'):
                    parts.append({'type': 'thinking', 'text': _strip_ansi(str(block.get('thinking') or block.get('text') or ''))})
                elif kind == 'tool_use':
                    parts.append({'type': 'tool_use', 'id': block.get('id'),
                                  'name': block.get('name'),
                                  'inputSummary': json.dumps(block.get('input') or {}, ensure_ascii=False)})
                elif kind == 'tool_result':
                    result = block.get('content', '')
                    if isinstance(result, list):
                        result = '\n'.join(str(b.get('text', '')) for b in result if isinstance(b, dict))
                    messages.append({'role': 'tool_result', 'uuid': identity + ':' + str(block.get('tool_use_id', 'result')),
                                     'toolUseId': block.get('tool_use_id'), 'content': _strip_ansi(str(result)), 'timestamp': stamp})
                elif kind == 'image':
                    image = block.get('source') or {}
                    if isinstance(image, dict) and image.get('type') == 'base64':
                        images.append(f"data:{image.get('media_type', 'image/png')};base64,{image.get('data', '')}")
            if role == 'assistant':
                msg['parts'] = parts
            else:
                msg['content'] = '\n'.join(texts)
            if images:
                msg['images'] = images
            if not parts and not texts and not images:
                continue
        else:
            continue
        messages.append(msg)
    if len(_TRANSCRIPT_CACHE) >= _TRANSCRIPT_CACHE_MAX:
        _TRANSCRIPT_CACHE.pop(next(iter(_TRANSCRIPT_CACHE)))
    _TRANSCRIPT_CACHE[cache_key] = [dict(m) for m in messages]
    return messages


def _session(state: dict, pane: dict | None = None) -> AgentSession | None:
    sid = str(state.get('conversation_id') or '')
    if sid and not _UUID.fullmatch(sid):
        return None
    if not sid and not pane:
        return None
    pending = not sid
    sid = sid or 'tmux:agy:' + pane['paneId']
    cwd = str((pane or {}).get('cwd') or state.get('cwd') or '')
    path = str(state.get('transcript_path') or '')
    model = state.get('model') if isinstance(state.get('model'), dict) else {}
    agent_state = state.get('agent_state') or 'idle'
    context = state.get('context_window') or {}
    current_usage = context.get('current_usage') or {}
    context_tokens = sum(current_usage.get(key, 0) or 0 for key in
                         ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'))
    context_window = int(context.get('context_window_size') or 0)
    status_line: dict = {
        'model': str(model.get('id') or ''),
        'effort': str(model.get('effort') or ''),
        'contextWindow': context_window,
        'contextPercent': round(float(context.get('used_percentage') or 0), 1),
        'contextTokens': context_tokens if current_usage else int(context.get('total_input_tokens') or 0),
        'updatedAt': state.get('updatedAt'),
    }
    if context_window > 0:
        status_line['windowSource'] = 'agy'
    if (context_window <= 0 or not status_line['model']) and path and not pending and os.path.isfile(path):
        from ..session_status import agy_status as _agy_transcript_status
        transcript_status = _agy_transcript_status(path)
        if transcript_status:
            if not status_line['model'] and transcript_status.get('model'):
                status_line['model'] = transcript_status['model']
            if not status_line.get('apiModel') and transcript_status.get('apiModel'):
                status_line['apiModel'] = transcript_status['apiModel']
            if not status_line['effort'] and transcript_status.get('effort'):
                status_line['effort'] = transcript_status['effort']
            if context_window <= 0 and transcript_status.get('contextWindow'):
                status_line['contextWindow'] = transcript_status['contextWindow']
                status_line['contextTokens'] = transcript_status['contextTokens']
                status_line['contextPercent'] = transcript_status['contextPercent']
                status_line['windowSource'] = transcript_status.get('windowSource', 'model-inferred')
                if transcript_status.get('updatedAt'):
                    status_line['updatedAt'] = transcript_status['updatedAt']
    waiting = bool(state.get('tool_confirmation_pending')) or agent_state == 'reviewing'
    status = 'waiting_for_input' if waiting else 'running' if agent_state in ('working', 'tool_use', 'initializing') else 'idle'
    has_history = bool((path and os.path.isfile(path)) or (path and not pending and _conversation_db_path(path, sid)))
    raw = {'cwdShort': os.path.basename(cwd), 'hasHistory': has_history,
           'model': str(model.get('display_name') or model.get('id') or status_line.get('model') or ''),
           'pendingThread': pending, 'agentState': agent_state,
           'waiting': {'waiting': waiting, 'kind': 'approval' if waiting else ''},
           'statusLine': status_line}
    if path and not pending:
        raw['jsonlPath'] = path
    if pane:
        raw.update({'pid': pane['pid'], 'tmuxWindowId': pane['windowId'], 'tmuxPaneId': pane['paneId'],
                    'inTmux': pane['name'] + ':' + pane['index']})
    msgs = _record_messages(path, sid) if path and not pending else []
    last_user_msg = ''
    for item in reversed(msgs):
        if item.get('role') == 'user' and item.get('content'):
            last_user_msg = str(item['content']).strip()[:200]
            break
    if last_user_msg:
        raw['lastUserMessage'] = last_user_msg
    return AgentSession('agy', sid, cwd, alive=bool(pane),
                        status=status if pane else 'history_only',
                        title=str(state.get('conversation_title') or os.path.basename(cwd) or 'Antigravity'),
                        tmux_session=raw.get('inTmux'),
                        owner_user_id=state.get('ownerUserId') or None,
                        owner_username=state.get('ownerUsername') or None,
                        last_activity=state.get('updatedAt'), capabilities=AgyHarness.capabilities,
                        message_count=len(msgs),
                        raw=raw)


from ..sessions.tooling import agy_session_settings as session_settings


class AgyHarness:
    name = 'agy'
    capabilities = AgentCapabilities(history=True, resume=True, summary=True, stream=False, fork=False)

    def discover_sessions(self) -> list[AgentSession]:
        result = {}
        for path in (state_root() / 'sessions').glob('*.json'):
            session = _session(_read_json(path))
            if session:
                result[session.session_id] = session
        for pane in _live_panes():
            state = _pane_state(pane)
            env = _process_env(pane['pid'])
            state['ownerUserId'] = env.get('CC_OWNER_USER_ID') or state.get('ownerUserId')
            state['ownerUsername'] = env.get('CC_OWNER_USERNAME') or state.get('ownerUsername')
            _remember_session(state)
            session = _session(state, pane)
            if session:
                result[session.session_id] = session
        return list(result.values())

    def get_session(self, session_id: str) -> AgentSession | None:
        return next((s for s in self.discover_sessions() if s.session_id == session_id), None)

    def create_session(self, spec: AgentSessionCreate) -> HarnessResult:
        from ..sessions.tmux_launch import create_tmux_session
        if spec.headless:
            return HarnessResult(False, error='Use agy in tmux; MOSS headless mode is not available for this adapter')
        if spec.fork_session_id:
            return HarnessResult(False, error='Use /fork in the agy terminal to create a native conversation branch')
        if spec.resume_session_id and not _UUID.fullmatch(spec.resume_session_id):
            return HarnessResult(False, error='Agy resume requires a full conversation UUID')
        extra_kwargs = {"manager_url": spec.manager_url or None}
        if spec.model:
            extra_kwargs["model"] = spec.model
        result = create_tmux_session(spec.name, spec.cwd, spec.resume_session_id, spec.dangerous,
                                     'agy', spec.owner_user_id, spec.owner_username, spec.prompt,
                                     **extra_kwargs)
        if result.get('success'):
            try:
                info = subprocess.run(['tmux', 'display-message', '-p', '-t', result['name'],
                                       '#{pane_id}\t#{window_id}\t#{window_index}'],
                                      capture_output=True, text=True, timeout=3, check=True)
                pane, window, index = info.stdout.strip().split('\t')
                result.update({'sessionId': spec.resume_session_id or 'tmux:agy:' + pane,
                               'tmuxPaneId': pane, 'tmuxWindowId': window,
                               'tmuxSession': result['name'] + ':' + index,
                               'pendingThread': not bool(spec.resume_session_id)})
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                from ..sessions.tmux_sessions import kill_tmux_session
                kill_tmux_session(result['name'])
                return HarnessResult(False, error=f'Agy pane identity unavailable: {exc}')
        return HarnessResult(bool(result.get('success')), result, str(result.get('error') or ''))

    def get_history(self, session_id: str, limit: int = 200, offset: int = 0) -> AgentSessionHistory | None:
        session = self.get_session(session_id)
        if not session:
            return None
        messages = _record_messages(str(session.raw.get('jsonlPath') or ''), session_id)
        end = max(0, len(messages) - max(0, offset))
        start = max(0, end - limit) if limit > 0 else 0
        return AgentSessionHistory(session_id, 'agy', session.cwd, messages[start:end], start > 0)

    def _live_session(self, session_id: str) -> AgentSession | None:
        session = self.get_session(session_id)
        return session if session and session.alive and session.raw.get('tmuxPaneId') else None

    def send_message(self, session_id: str, message: str) -> HarnessResult:
        from ..sessions.tmux_input import send_tmux_prompt
        session = self._live_session(session_id)
        if not session:
            return HarnessResult(False, error='Conversation is no longer active in its agy pane')
        if not (message or '').strip():
            return HarnessResult(False, error='Empty message')
        result = send_tmux_prompt(session.raw['tmuxPaneId'], message)
        return HarnessResult(bool(result.get('success')), result, str(result.get('error') or ''))

    def interrupt(self, session_id: str) -> HarnessResult:
        session = self._live_session(session_id)
        if not session:
            return HarnessResult(False, error='Conversation is no longer active in its agy pane')
        try:
            subprocess.run(['tmux', 'send-keys', '-t', session.raw['tmuxPaneId'], 'C-c'],
                           capture_output=True, text=True, timeout=3, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            return HarnessResult(False, error=str(exc))
        return HarnessResult(True, {'harness': 'agy', 'tmuxSession': session.tmux_session})

    def kill_session(self, session_id: str) -> HarnessResult:
        session = self._live_session(session_id)
        if not session:
            return HarnessResult(False, error='Conversation is no longer active in its agy pane')
        try:
            subprocess.run(['tmux', 'kill-pane', '-t', session.raw['tmuxPaneId']],
                           capture_output=True, text=True, timeout=3, check=True)
        except (OSError, subprocess.SubprocessError) as exc:
            return HarnessResult(False, error=str(exc))
        return HarnessResult(True, {'harness': 'agy'})

    def get_status(self, session_id: str) -> AgentSessionStatus | None:
        session = self.get_session(session_id)
        if not session:
            return None
        waiting = session.raw.get('waiting') or {'waiting': False}
        if session.alive:
            from ..sessions.pane_state import check_tmux_waiting
            screen = check_tmux_waiting('agy:' + session_id, session.raw['tmuxPaneId'])
            if screen and screen.get('waiting'):
                # Keep native controls for approvals as well as slash panels.
                waiting = {**screen, 'kind': 'panel'}
        status = 'waiting_for_input' if waiting.get('waiting') else session.status
        return AgentSessionStatus(session_id, 'agy', status, waiting, session.tmux_session)
