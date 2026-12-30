"""Background shell tasks of a Claude Code session (read-only).

Claude Code runs a backgrounded Bash command detached and writes its output to
``/tmp/claude-<uid>/<slug>/<sid>/tasks/<taskId>.output``. The parent transcript
records the other facts:

* start: a tool result with ``toolUseResult.backgroundTaskId`` (or the text
  "running in background with ID: <id>"), linked by ``tool_use_id`` to the Bash
  call that carries the command;
* end: a ``<task-notification>`` with ``<task-id>``, ``<status>`` and ``<summary>``.

Subagents also notify through ``<task-notification>``; they are told apart by
having no start record here (see ``subagents.py`` for those).
"""

from __future__ import annotations

import json
import os
import re
import time

from .session_status import _scan

TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_BG_TEXT_RE = re.compile(r"running in background with ID: ([A-Za-z0-9_-]+)(?:\. Output is being written to: (\S+))?")
_TASK_ID_RE = re.compile(r"<task-id>([^<]+)</task-id>")
_STATUS_RE = re.compile(r"<status>([^<]+)</status>")
_SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>", re.S)
_EXIT_RE = re.compile(r"\(exit code (-?\d+)\)|exit (-?\d+)")
_MAX_CMDS = 400
MAX_TAIL = 64 * 1024

_DAEMON_CMD_RE = re.compile(
    r"(?:"
    r"\b(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:dev|start|serve|preview)\b"
    r"|\b(?:npx\s+)?(?:vite|next\s+dev|nuxt\s+dev|astro\s+dev|webpack-dev-server|react-scripts\s+start|ng\s+serve|http-server|live-server)\b"
    r"|\b(?:uvicorn|gunicorn|hypercorn|daphne)\b"
    r"|\bpython[0-9.]*\s+-m\s+http\.server\b"
    r"|\b(?:flask\s+run|manage\.py\s+runserver|streamlit\s+run|tensorboard)\b"
    r"|\bhermes\s+gateway\s+(?:run|start|restart)\b"
    r"|\bprocess_supervisor\.sh\b"
    r")",
    re.I,
)
_CLAUDE_FD_TASK_RE = re.compile(
    r"/([^/]+)/([0-9a-fA-F-]{8,64})/tasks/([A-Za-z0-9_-]{1,64})\.output$"
)
_INTERNAL_SIDECAR_RE = re.compile(
    r"(?:"
    r"\bcodex-code-mode\b"
    r"|\bapp-server-daemon\b"
    r"|/codex/packages/"
    r"|\bclaude(?:\.exe)?\s+daemon\s+run\b"
    r"|@modelcontextprotocol"
    r"|\bmcp[-_]server\b"
    r"|\bfastmcp\b"
    r")",
    re.I,
)


def _looks_like_daemon_command(command: str) -> bool:
    """Heuristic for long-lived dev servers / supervisors that are not finite batch tasks."""
    cmd = " ".join(str(command or "").split())
    if not cmd:
        return False
    return bool(_DAEMON_CMD_RE.search(cmd))


def _proc_started_iso(pid: int) -> str | None:
    """Best-effort ISO-8601 UTC start timestamp for a live Linux PID."""
    try:
        st = os.stat(f"/proc/{int(pid)}")
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(st.st_mtime))
    except (OSError, ValueError):
        return None


def _wanted(line: bytes) -> bool:
    return (
        b"backgroundTaskId" in line
        or b"running in background" in line
        or b"task-notification" in line
        or b'"name":"Bash"' in line
        or b'"name": "Bash"' in line
    )


def _texts(record: dict) -> list[str]:
    out = []
    if isinstance(record.get("content"), str):
        out.append(record["content"])
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        out.append(content)
    elif isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("text"), str):
                out.append(item["text"])
            inner = item.get("content")
            if isinstance(inner, str):
                out.append(inner)
            elif isinstance(inner, list):
                out.extend(p.get("text", "") for p in inner if isinstance(p, dict))
    return out


def _fold(facts: dict, record: dict) -> None:
    cmds = facts.setdefault("_cmds", {})
    tasks = facts.setdefault("tasks", {})
    kind = record.get("type")
    message = record.get("message") if isinstance(record.get("message"), dict) else {}
    content = message.get("content") if isinstance(message.get("content"), list) else []

    if kind == "assistant":
        for item in content:
            if isinstance(item, dict) and item.get("type") == "tool_use" and item.get("name") == "Bash":
                inp = item.get("input") or {}
                cmds[item.get("id")] = {"command": str(inp.get("command") or ""),
                                        "description": str(inp.get("description") or "")}
        while len(cmds) > _MAX_CMDS:
            cmds.pop(next(iter(cmds)))
        return

    texts = _texts(record)
    if kind == "user":
        tool_use_id = next((i.get("tool_use_id") for i in content
                            if isinstance(i, dict) and i.get("type") == "tool_result"), None)
        tur = record.get("toolUseResult")
        task_id = tur.get("backgroundTaskId") if isinstance(tur, dict) else None
        output = ""
        if not task_id:
            for text in texts:
                m = _BG_TEXT_RE.search(text)
                if m:
                    task_id, output = m.group(1), m.group(2) or ""
                    break
        if task_id and not str(task_id).startswith("<"):
            cmd = cmds.get(tool_use_id, {})
            row = tasks.setdefault(task_id, {})
            row.setdefault("startedAt", record.get("timestamp"))
            row.setdefault("command", cmd.get("command", ""))
            row.setdefault("description", cmd.get("description", ""))
            if output:
                row.setdefault("outputFile", output)

    for text in texts:
        if "<task-notification>" not in text:
            continue
        tid, st = _TASK_ID_RE.search(text), _STATUS_RE.search(text)
        if tid and st:
            row = tasks.setdefault(tid.group(1).strip(), {})
            row["status"] = st.group(1).strip()
            row["endedAt"] = record.get("timestamp")
            summary = _SUMMARY_RE.search(text)
            row["summary"] = summary.group(1).strip() if summary else ""


_TMP_ROOT = f"/tmp/claude-{os.getuid()}"
_found: dict[tuple[str, str], tuple[float, str | None]] = {}
_NEGATIVE_TTL = 30.0


def _resolve_output(jsonl: str, task_id: str, hinted: str = "") -> str | None:
    """Locate the task's output file under this user's /tmp/claude-<uid>/ only.

    Never glob across /tmp: it holds every user's and every probe's directory,
    and a wildcard walk of it on each poll starves the server's worker threads.
    """
    if not TASK_ID_RE.match(task_id):
        return None
    sid = os.path.splitext(os.path.basename(jsonl))[0]
    key = (sid, task_id)
    hit = _found.get(key)
    now = time.time()
    if hit and (hit[1] or now - hit[0] < _NEGATIVE_TTL):
        if hit[1] is None or os.path.isfile(hit[1]):
            return hit[1]
    candidates = [hinted] if hinted else []
    try:
        candidates += [os.path.join(_TMP_ROOT, slug, sid, "tasks", f"{task_id}.output")
                       for slug in os.listdir(_TMP_ROOT)]
    except OSError:
        pass
    for path in candidates:
        real = os.path.realpath(path)
        if real.startswith(_TMP_ROOT + "/") and os.path.basename(path) == f"{task_id}.output" and os.path.isfile(real):
            if len(_found) > 2000:
                _found.clear()
            _found[key] = (now, real)
            return real
    _found[key] = (now, None)
    return None


def _thread_child_pids(pid: int) -> list[int] | None:
    """Direct child PIDs across all threads of ``pid`` (None when unreadable).

    Multi-threaded runtimes (Go in Antigravity CLI, Rust/Tokio in Codex) fork
    subprocesses from worker threads, whose children live under
    ``/proc/<pid>/task/<tid>/children`` rather than only the main thread.
    """
    task_root = f"/proc/{int(pid)}/task"
    try:
        tids = os.listdir(task_root)
    except (OSError, ValueError):
        return None
    seen: set[int] = set()
    out: list[int] = []
    readable = False
    for tid in tids:
        try:
            with open(f"{task_root}/{tid}/children") as f:
                readable = True
                for raw in f.read().split():
                    kid = int(raw)
                    if kid not in seen:
                        seen.add(kid)
                        out.append(kid)
        except (OSError, ValueError):
            continue
    return out if readable else None


def child_cmdlines(pid: int) -> list[str] | None:
    """Command lines of the session's direct children (None when unreadable)."""
    kids = _thread_child_pids(pid)
    if kids is None:
        return None
    out = []
    for kid in kids:
        try:
            with open(f"/proc/{kid}/cmdline", "rb") as f:
                out.append(" ".join(f.read().decode("utf-8", errors="replace").split("\0")))
        except OSError:
            continue
    return out


def _probe(command: str) -> str:
    """A command prefix that survives the shell re-quoting Claude applies (up to the first quote)."""
    head = re.split(r"['\"\\$`]", " ".join(command.split()), maxsplit=1)[0]
    return head[:60].strip()


def _claude_live_fd_tasks(pid: int) -> dict[str, dict] | None:
    """Inspect direct children's FDs to find exact live Claude background task IDs.

    Claude redirects every backgrounded shell's stdout/stderr to
    ``/tmp/claude-<uid>/<slug>/<sid>/tasks/<taskId>.output``. Even after ``/clear``
    rotates the foreground session ID (or unlinks the old output path), the
    surviving child shell still holds that FD open, giving an exact task mapping.
    """
    kids = _thread_child_pids(pid)
    if kids is None:
        return None
    found: dict[str, dict] = {}
    root_prefix = os.path.realpath(_TMP_ROOT) + os.sep
    raw_prefix = _TMP_ROOT.rstrip("/") + "/"
    for kid in kids:
        fd_dir = f"/proc/{kid}/fd"
        try:
            fd_names = os.listdir(fd_dir)
        except OSError:
            continue
        for fd_name in fd_names:
            fd_path = f"{fd_dir}/{fd_name}"
            try:
                link = os.readlink(fd_path)
            except OSError:
                continue
            deleted = link.endswith(" (deleted)")
            clean = link[:-len(" (deleted)")] if deleted else link
            if not (clean.startswith(raw_prefix) or os.path.realpath(clean).startswith(root_prefix)):
                continue
            m = _CLAUDE_FD_TASK_RE.search(clean)
            if not m:
                continue
            slug, origin_sid, task_id = m.group(1), m.group(2), m.group(3)
            if not TASK_ID_RE.match(task_id) or task_id in found:
                continue
            found[task_id] = {
                "kid": kid,
                "slug": slug,
                "originSid": origin_sid,
                "outputPath": clean,
                "fdPath": fd_path,
                "deleted": deleted,
            }
    return found


def _fallback_child_command(kid: int) -> str:
    """Extract a readable user command from a background shell process subtree."""
    desc = descendant_cmdlines(kid, limit=16) or []
    for cmd in desc:
        norm = " ".join(cmd.split()).strip()
        if norm and "shell-snapshots/snapshot-" not in norm:
            return norm
    try:
        with open(f"/proc/{kid}/cmdline", "rb") as f:
            raw = " ".join(f.read().decode("utf-8", errors="replace").split("\0")).strip()
        if " eval " in raw:
            return raw.split(" eval ", 1)[1].strip()
        return raw
    except OSError:
        return ""


def list_background_tasks(jsonl: str | None, alive: bool = True, pid: int = 0) -> list[dict]:
    """Backgrounded Bash tasks of one session, newest first.

    A task without a completion notice is "running" only while the session is
    alive and either holds a live ``tasks/<taskId>.output`` FD under ``pid`` or
    matches one of its child process command lines. Surviving background shells
    from before ``/clear`` in the same Claude process are also surfaced.
    """
    if not jsonl or not os.path.isfile(jsonl):
        return []
    facts = _scan("bg-tasks", jsonl, _wanted, _fold) or {}
    known_tasks = facts.get("tasks") or {}
    fd_tasks = _claude_live_fd_tasks(pid) if (alive and pid) else None

    rows = []
    for task_id, t in known_tasks.items():
        if not t.get("startedAt"):
            continue  # a subagent notification, not a shell task
        path = _resolve_output(jsonl, task_id, t.get("outputFile", ""))
        fd_info = (fd_tasks or {}).get(task_id)
        size = mtime = None
        stat_target = path or (fd_info["fdPath"] if fd_info else None)
        if stat_target:
            try:
                st = os.stat(stat_target)
                size, mtime = st.st_size, st.st_mtime
            except OSError:
                pass
        status = t.get("status") or "running"
        exit_code = None
        m = _EXIT_RE.search(t.get("summary", ""))
        if m:
            exit_code = int(m.group(1) or m.group(2))
        cmd_str = t.get("command", "")
        rows.append({
            "taskId": task_id, "status": status, "command": cmd_str,
            "description": t.get("description", ""), "summary": t.get("summary", ""),
            "isDaemon": _looks_like_daemon_command(cmd_str),
            "exitCode": exit_code, "startedAt": t.get("startedAt"), "endedAt": t.get("endedAt"),
            "outputBytes": size, "outputAt": mtime, "hasOutput": bool(path or fd_info),
        })

    # Surface background shells still running under this Claude PID after /clear.
    if fd_tasks:
        project_dir = os.path.dirname(os.path.abspath(jsonl))
        slug_name = os.path.basename(project_dir)
        extra_roots: list[str] = []
        try:
            from .session_manager import get_projects_dirs
            extra_roots = [os.path.join(pdir, slug_name) for pdir in get_projects_dirs()]
        except Exception:
            extra_roots = []
        origin_cache: dict[str, dict] = {}
        for task_id, info in fd_tasks.items():
            if task_id in known_tasks and known_tasks[task_id].get("startedAt"):
                continue
            origin_sid = info["originSid"]
            if origin_sid not in origin_cache:
                cand_paths = [os.path.join(project_dir, f"{origin_sid}.jsonl")] + [
                    os.path.join(rdir, f"{origin_sid}.jsonl") for rdir in extra_roots
                ]
                cand_jsonl = next((cp for cp in cand_paths if os.path.isfile(cp)), "")
                origin_cache[origin_sid] = (
                    (_scan("bg-tasks", cand_jsonl, _wanted, _fold) or {}).get("tasks") or {}
                    if cand_jsonl else {}
                )
            ot = origin_cache[origin_sid].get(task_id) or {}
            cmd_str = str(ot.get("command") or "") or _fallback_child_command(info["kid"])
            desc_str = str(ot.get("description") or "")
            started_at = ot.get("startedAt") or _proc_started_iso(info["kid"]) or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            stat_target = info["outputPath"] if (not info["deleted"] and os.path.isfile(info["outputPath"])) else info["fdPath"]
            size = mtime = None
            try:
                st = os.stat(stat_target)
                size, mtime = st.st_size, st.st_mtime
            except OSError:
                pass
            rows.append({
                "taskId": task_id,
                "status": "running",
                "command": cmd_str,
                "description": desc_str,
                "summary": "",
                "isDaemon": _looks_like_daemon_command(cmd_str),
                "exitCode": None,
                "startedAt": started_at,
                "endedAt": None,
                "outputBytes": size,
                "outputAt": mtime,
                "hasOutput": True,
            })

    rows.sort(key=lambda r: r["startedAt"] or "", reverse=True)
    kids = child_cmdlines(pid) if alive and pid else None
    if kids is not None:
        filtered_kids = [k for k in kids if not _INTERNAL_SIDECAR_RE.search(k)]
        desc_lines = descendant_cmdlines(pid) if (alive and pid and filtered_kids) else None
        all_lines = list(filtered_kids) + [d for d in (desc_lines or []) if not _INTERNAL_SIDECAR_RE.search(d)]
        blob = "\n".join(" ".join(k.split()) for k in all_lines)
        claimed_kids = {info["kid"] for info in (fd_tasks or {}).values()}
        spare = max(0, len(filtered_kids) - len(claimed_kids))
        for r in rows:
            if r["status"] != "running":
                continue
            if fd_tasks and r["taskId"] in fd_tasks:
                continue
            probe = _probe(r["command"])
            if len(probe) >= 8:
                if probe not in blob:
                    r["status"] = "stopped"
            elif spare > 0:
                spare -= 1
            else:
                r["status"] = "stopped"
    elif not alive:
        for r in rows:
            if r["status"] == "running":
                r["status"] = "stopped"
    return rows[:100]


def read_output(jsonl: str | None, task_id: str, tail: int = 16 * 1024, pid: int = 0) -> dict | None:
    """Last ``tail`` bytes of a task's output, or None when the task is unknown."""
    if not jsonl or not TASK_ID_RE.match(task_id or ""):
        return None
    facts = _scan("bg-tasks", jsonl, _wanted, _fold) or {}
    t = (facts.get("tasks") or {}).get(task_id)
    fd_info = (_claude_live_fd_tasks(pid) or {}).get(task_id) if pid else None
    if (not t or not t.get("startedAt")) and not fd_info:
        return None
    path = _resolve_output(jsonl, task_id, (t or {}).get("outputFile", "")) if t else None
    if not path and fd_info:
        if not fd_info["deleted"] and os.path.isfile(fd_info["outputPath"]):
            real = os.path.realpath(fd_info["outputPath"])
            if real.startswith(os.path.realpath(_TMP_ROOT) + os.sep):
                path = real
        else:
            # Verify the live FD still points to a Claude task output before reading.
            try:
                cur_link = os.readlink(fd_info["fdPath"])
                clean = cur_link[:-len(" (deleted)")] if cur_link.endswith(" (deleted)") else cur_link
                if clean.startswith(_TMP_ROOT.rstrip("/") + "/") and _CLAUDE_FD_TASK_RE.search(clean):
                    path = fd_info["fdPath"]
            except OSError:
                path = None
    if not path:
        return {"text": "", "size": 0, "truncated": False, "missing": True}
    tail = max(1, min(int(tail), MAX_TAIL))
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            f.seek(max(0, size - tail))
            data = f.read(tail)
    except OSError:
        return {"text": "", "size": 0, "truncated": False, "missing": True}
    return {"text": data.decode("utf-8", errors="replace"), "size": size, "truncated": size > tail, "missing": False}


# ---------------------------------------------------------------------- Codex
#
# Codex has no task files. In classic tool mode, a command that outlives its yield
# window answers "Process running with session ID N"; in modern code-mode (`exec`
# custom_tool_call), `tools.exec_command` / `tools.write_stdin` emit JSON chunks
# carrying `"session_id": N` while running and `"exit_code": X` when finished
# (plus `Script running with cell ID N` / `wait` for long JS cells). Surviving
# background shell children under the live Codex PID are cross-checked directly.

_CODEX_RUNNING_RE = re.compile(r"Process running with session ID (\d+)")
_CODEX_EXITED_RE = re.compile(r"Process exited with code (-?\d+)")
_CODEX_CELL_RUNNING_RE = re.compile(r"Script running with cell ID ([A-Za-z0-9_-]+)")
_CODEX_JS_STRING = r"""("(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)"""
_CODEX_JS_CMD_RE = re.compile(r"\bcmd\s*:\s*" + _CODEX_JS_STRING)
_CODEX_JS_SESSION_ID_RE = re.compile(r"\bsession_id\s*:\s*['\"]?(\d+)['\"]?")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\r(?!\n)")
_MAX_CODEX_CALLS = 400
_MAX_CODEX_OUT = 256 * 1024


def _codex_js_unquote(literal: str) -> str:
    if not literal or len(literal) < 2:
        return literal
    q, body = literal[0], literal[1:-1]
    if q == "`":
        return body
    if q == "'":
        body = body.replace("\\'", "'").replace('"', '\\"')
    else:
        body = body.replace("\\'", "'")
    try:
        return json.loads('"' + body + '"')
    except ValueError:
        return body


def _codex_output_texts(raw_output) -> list[str]:
    items = None
    if isinstance(raw_output, list):
        items = raw_output
    elif isinstance(raw_output, str):
        stripped = raw_output.strip()
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    items = parsed
            except ValueError:
                items = None
        if items is None:
            return [raw_output]
    else:
        return []
    out: list[str] = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            out.append(item["text"])
        elif isinstance(item, str):
            out.append(item)
    return out


def _codex_iter_result_dicts(obj):
    if isinstance(obj, dict):
        if "session_id" in obj or "exit_code" in obj or "chunk_id" in obj:
            yield obj
        for v in obj.values():
            if isinstance(v, (dict, list)):
                yield from _codex_iter_result_dicts(v)
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                yield from _codex_iter_result_dicts(item)


def _codex_wanted(line: bytes) -> bool:
    return (
        (b'"function_call' in line or b'"custom_tool_call' in line)
        and (
            b"exec_command" in line
            or b"write_stdin" in line
            or b'"name":"exec"' in line
            or b'"name": "exec"' in line
            or b'"name":"wait"' in line
            or b'"name": "wait"' in line
            or b"Process " in line
            or b"session_id" in line
            or b"exit_code" in line
            or b"cell ID" in line
        )
    )


def _codex_fold(facts: dict, record: dict) -> None:
    payload = record.get("payload")
    if record.get("type") != "response_item" or not isinstance(payload, dict):
        return
    calls = facts.setdefault("_calls", {})
    tasks = facts.setdefault("tasks", {})
    kind, ts = payload.get("type"), record.get("timestamp")
    name = str(payload.get("name") or "")

    if kind == "function_call" and name in ("exec_command", "write_stdin", "wait"):
        try:
            args = json.loads(payload.get("arguments") or "{}")
        except ValueError:
            return
        if name == "exec_command":
            calls[payload.get("call_id")] = {"kind": "exec", "cmd": str(args.get("cmd") or ""), "ts": ts}
        elif name == "write_stdin":
            calls[payload.get("call_id")] = {"kind": "stdin", "sid": str(args.get("session_id") or "")}
        elif name == "wait" and args.get("cell_id"):
            calls[payload.get("call_id")] = {"kind": "cell_wait", "sid": f"cell-{args.get('cell_id')}"}
        while len(calls) > _MAX_CODEX_CALLS:
            calls.pop(next(iter(calls)))
        return

    if kind == "custom_tool_call" and name == "exec":
        code = str(payload.get("input") or payload.get("arguments") or "")
        cmds = [_codex_js_unquote(m.group(1)).strip() for m in _CODEX_JS_CMD_RE.finditer(code)]
        cmds = [c for c in cmds if c]
        sids = _CODEX_JS_SESSION_ID_RE.findall(code)
        if cmds:
            calls[payload.get("call_id")] = {
                "kind": "exec",
                "cmd": " ; ".join(cmds),
                "cmds": cmds,
                "ts": ts,
            }
        elif sids:
            calls[payload.get("call_id")] = {"kind": "stdin", "sid": str(sids[0]), "sids": sids, "ts": ts}
        else:
            calls[payload.get("call_id")] = {"kind": "js_cell", "cmd": " ".join(code.split())[:160], "ts": ts}
        while len(calls) > _MAX_CODEX_CALLS:
            calls.pop(next(iter(calls)))
        return

    if kind not in ("function_call_output", "custom_tool_call_output"):
        return
    call = calls.get(payload.get("call_id"))
    if not call:
        return
    texts = _codex_output_texts(payload.get("output"))
    if not texts:
        return
    joined = "\n".join(texts)

    # 1. Check code-mode JSON payloads ({"session_id": 9082, "output": "..."} / {"exit_code": 0, ...})
    handled_json = False
    for text_part in texts:
        t_strip = text_part.strip()
        if not (t_strip.startswith("{") or t_strip.startswith("[")):
            continue
        try:
            parsed_json = json.loads(t_strip)
        except ValueError:
            continue
        for idx_obj, res_obj in enumerate(_codex_iter_result_dicts(parsed_json)):
            raw_sid = res_obj.get("session_id")
            sid = str(raw_sid) if raw_sid not in (None, "") else str(call.get("sid") or "")
            exit_code = res_obj.get("exit_code")
            if not sid:
                continue
            if call["kind"] == "stdin" and sid not in tasks:
                continue
            handled_json = True
            cmd_list = call.get("cmds") or []
            cmd_for_row = cmd_list[idx_obj] if idx_obj < len(cmd_list) else str(call.get("cmd") or "")
            row = tasks.setdefault(sid, {"startedAt": call.get("ts") or ts, "command": "", "description": "", "out": ""})
            if call["kind"] == "exec" and cmd_for_row:
                row["command"] = cmd_for_row
                row["startedAt"] = call.get("ts") or row["startedAt"]
            chunk_out = str(res_obj.get("output") or "")
            if chunk_out:
                row["out"] = (row["out"] + _ANSI_RE.sub("", chunk_out))[-_MAX_CODEX_OUT:]
            row["outAt"] = ts
            if exit_code is not None:
                try:
                    code_int = int(exit_code)
                except (TypeError, ValueError):
                    code_int = 1
                row["status"] = "completed" if code_int == 0 else "failed"
                row["summary"] = f"(exit code {code_int})"
                row["endedAt"] = ts
    if handled_json:
        return

    # 2. Check long JS cell yield/wait ("Script running with cell ID 552" -> wait -> "Script completed")
    cell_running = _CODEX_CELL_RUNNING_RE.search(joined)
    if cell_running and call["kind"] in ("exec", "js_cell"):
        cell_sid = f"cell-{cell_running.group(1)}"
        row = tasks.setdefault(cell_sid, {"startedAt": call.get("ts") or ts, "command": "", "description": "", "out": ""})
        row["command"] = str(call.get("cmd") or row["command"])
        _, sep, body = joined.partition("Output:\n")
        if sep and body:
            row["out"] = (row["out"] + _ANSI_RE.sub("", body))[-_MAX_CODEX_OUT:]
        row["outAt"] = ts
        return
    if call["kind"] == "cell_wait":
        cell_sid = str(call.get("sid") or "")
        if cell_sid in tasks and "Script completed" in joined:
            row = tasks[cell_sid]
            row["status"] = "completed"
            row["summary"] = "(exit code 0)"
            row["endedAt"] = ts
            row["outAt"] = ts
        return

    # 3. Classic function_call text format ("Process running with session ID N")
    running, exited = _CODEX_RUNNING_RE.search(joined), _CODEX_EXITED_RE.search(joined)
    sid = call.get("sid") or (running.group(1) if running and call["kind"] == "exec" else "")
    if not sid:
        return
    if call["kind"] == "stdin" and sid not in tasks:
        return  # started in an earlier rollout; no command to show
    row = tasks.setdefault(sid, {"startedAt": call.get("ts") or ts, "command": "", "description": "", "out": ""})
    if call["kind"] == "exec":
        row["command"] = call["cmd"]
        row["startedAt"] = call.get("ts") or row["startedAt"]
    head, sep, body = joined.partition("Output:\n")
    row["out"] = (row["out"] + _ANSI_RE.sub("", body if sep else ""))[-_MAX_CODEX_OUT:]
    row["outAt"] = ts
    if exited:
        code = int(exited.group(1))
        row["status"] = "completed" if code == 0 else "failed"
        row["summary"] = f"(exit code {code})"
        row["endedAt"] = ts


def descendant_cmdlines(pid: int, limit: int = 300) -> list[str] | None:
    """Command lines of every process below ``pid`` (None when unreadable)."""
    first = _thread_child_pids(pid)
    if first is None:
        return None
    out, frontier, depth, visited = [], [int(pid)], 0, {int(pid)}
    while frontier and depth < 5 and len(out) < limit:
        nxt = []
        for parent in frontier:
            kids = _thread_child_pids(parent) or []
            for kid in kids:
                if kid in visited:
                    continue
                visited.add(kid)
                try:
                    with open(f"/proc/{kid}/cmdline", "rb") as f:
                        out.append(" ".join(f.read().decode("utf-8", errors="replace").split("\0")))
                except OSError:
                    continue
                nxt.append(kid)
        frontier, depth = nxt, depth + 1
    return out


def _codex_direct_user_children(pid: int) -> list[tuple[int, str]] | None:
    """Direct child (pid, cmdline) pairs of a Codex binary, excluding internal sidecars."""
    kids = _thread_child_pids(pid)
    if kids is None:
        return None
    out: list[tuple[int, str]] = []
    for kid in kids:
        try:
            with open(f"/proc/{kid}/cmdline", "rb") as f:
                raw_parts = [p for p in f.read().decode("utf-8", errors="replace").split("\0") if p]
        except OSError:
            continue
        if not raw_parts:
            continue
        joined = " ".join(raw_parts).strip()
        if _INTERNAL_SIDECAR_RE.search(joined):
            continue
        # Strip leading `/bin/sh -c` or `/bin/bash -lc` wrapper for clean display.
        display = joined
        if len(raw_parts) >= 3 and os.path.basename(raw_parts[0]) in {"sh", "bash", "zsh", "dash"} and raw_parts[1] in {"-c", "-lc"}:
            display = raw_parts[2].strip() or joined
        out.append((kid, display))
    return out


def list_codex_background(jsonl: str | None, alive: bool = True, pid: int = 0) -> list[dict]:
    """Background commands of a Codex session, newest first."""
    if not jsonl or not os.path.isfile(jsonl):
        return []
    facts = _scan("codex-bg", jsonl, _codex_wanted, _codex_fold) or {}
    rows = []
    for sid, t in (facts.get("tasks") or {}).items():
        cmd_str = t.get("command", "")
        rows.append({
            "taskId": sid, "status": t.get("status") or "running", "command": cmd_str,
            "description": "", "summary": t.get("summary", ""),
            "isDaemon": _looks_like_daemon_command(cmd_str),
            "exitCode": None,
            "startedAt": t.get("startedAt"), "endedAt": t.get("endedAt"),
            "outputBytes": len(t.get("out", "").encode()), "outputAt": None, "hasOutput": bool(t.get("out")),
        })
        m = _EXIT_RE.search(rows[-1]["summary"])
        if m:
            rows[-1]["exitCode"] = int(m.group(1) or m.group(2))
    rows.sort(key=lambda r: r["startedAt"] or "", reverse=True)
    kids = descendant_cmdlines(pid) if alive and pid else None
    if kids is not None:
        direct_user = _codex_direct_user_children(pid) or []
        user_kids = [k for k in kids if not _INTERNAL_SIDECAR_RE.search(k)]
        blob = "\n".join(" ".join(k.split()) for k in user_kids)
        running_rows = [r for r in rows if r["status"] == "running"]
        if len(direct_user) == 0 and len(user_kids) == 0:
            for r in running_rows:
                r["status"] = "stopped"
        else:
            cap = len(direct_user) if direct_user else len(user_kids)
            matched = []
            short_unmatched = []
            for r in running_rows:
                probe = _probe(r["command"])
                if len(probe) >= 8:
                    if probe in blob:
                        matched.append(r)
                    else:
                        r["status"] = "stopped"
                else:
                    short_unmatched.append(r)
            keep_ids = {r["taskId"] for r in matched[:cap]}
            remaining = max(0, cap - len(keep_ids))
            for r in short_unmatched[:remaining]:
                keep_ids.add(r["taskId"])
            for r in running_rows:
                if r["status"] == "running" and r["taskId"] not in keep_ids:
                    r["status"] = "stopped"
        # Also surface live background terminal children detached from a finished
        # outer script (matching Codex TUI's "N background terminal running").
        running_cmds = [" ".join(r["command"].split()) for r in rows if r["status"] == "running"]
        for kid, display_cmd in direct_user:
            norm_disp = " ".join(display_cmd.split())
            probe = _probe(norm_disp)
            already_tracked = any(
                (probe and len(probe) >= 8 and probe in rc) or (rc and norm_disp in rc)
                for rc in running_cmds
            )
            if not already_tracked:
                rows.insert(0, {
                    "taskId": f"pid-{kid}",
                    "status": "running",
                    "command": display_cmd,
                    "description": "",
                    "summary": "",
                    "isDaemon": _looks_like_daemon_command(display_cmd),
                    "exitCode": None,
                    "startedAt": _proc_started_iso(kid) or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "endedAt": None,
                    "outputBytes": 0,
                    "outputAt": None,
                    "hasOutput": False,
                })
    elif not alive:
        for r in rows:
            if r["status"] == "running":
                r["status"] = "stopped"
    return rows[:100]


def read_codex_output(jsonl: str | None, task_id: str, tail: int = 16 * 1024) -> dict | None:
    if not jsonl or not os.path.isfile(jsonl):
        return None
    if str(task_id or "").startswith("pid-"):
        return {"text": "", "size": 0, "truncated": False, "missing": False}
    t = ((_scan("codex-bg", jsonl, _codex_wanted, _codex_fold) or {}).get("tasks") or {}).get(task_id)
    if t is None:
        return None
    tail = max(1, min(int(tail), MAX_TAIL))
    text = t.get("out", "")
    size = len(text.encode())
    return {"text": text[-tail:], "size": size, "truncated": len(text) > tail, "missing": False}


_CODEX_SUBAGENT_INDEX_CACHE: dict[str, tuple[float, dict[str, dict]]] = {}
_CODEX_SUBAGENT_INDEX_TTL = 4.0


def _codex_sub_parent_wanted(line: bytes) -> bool:
    return (
        b"spawn_agent" in line
        or b"close_agent" in line
        or b"resume_agent" in line
        or b"send_input" in line
        or b'"session_meta"' in line
    )


def _codex_sub_parent_fold(facts: dict, record: dict) -> None:
    rtype = record.get("type")
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return
    if rtype == "session_meta":
        sid = str(payload.get("id") or "")
        if sid:
            facts["parentSid"] = sid
        return
    if rtype != "response_item":
        return
    if payload.get("type") == "function_call":
        name = str(payload.get("name") or "")
        if name in {"spawn_agent", "close_agent", "resume_agent", "send_input"}:
            try:
                args = json.loads(payload.get("arguments") or "{}")
            except ValueError:
                args = {}
            if name == "spawn_agent":
                facts["hasSpawn"] = True
                spawns = facts.setdefault("spawns", [])
                spawns.append({
                    "taskName": str(args.get("task_name") or args.get("role") or "subagent"),
                    "toolUseId": str(payload.get("call_id") or ""),
                    "ts": record.get("timestamp"),
                })
            elif name == "close_agent":
                closed = facts.setdefault("closed", set())
                aid = str(args.get("id") or args.get("agent_id") or "").strip()
                if aid:
                    closed.add(aid)
            elif name in {"resume_agent", "send_input"}:
                closed = facts.get("closed")
                aid = str(args.get("id") or args.get("agent_id") or "").strip()
                if isinstance(closed, set) and aid in closed:
                    closed.discard(aid)


def _find_codex_sessions_root(jsonl: str) -> str | None:
    cur = os.path.dirname(os.path.abspath(jsonl))
    for _ in range(6):
        if os.path.basename(cur) == "sessions":
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return os.path.dirname(os.path.abspath(jsonl))


def _codex_subagent_rollouts(sessions_root: str, parent_sid: str) -> dict[str, dict]:
    now = time.monotonic()
    cache_key = f"{sessions_root}:{parent_sid}"
    hit = _CODEX_SUBAGENT_INDEX_CACHE.get(cache_key)
    if hit and (now - hit[0]) < _CODEX_SUBAGENT_INDEX_TTL:
        return hit[1]
    needle = parent_sid.encode("utf-8", errors="replace")
    found: dict[str, dict] = {}
    for dirpath, _dirnames, filenames in os.walk(sessions_root):
        for fname in filenames:
            if not fname.endswith(".jsonl") or parent_sid in fname:
                continue
            fpath = os.path.join(dirpath, fname)
            try:
                with open(fpath, "rb") as f:
                    first = f.readline()
                if needle not in first or b"subagent" not in first:
                    continue
                meta = json.loads(first)
            except (OSError, ValueError):
                continue
            pl = meta.get("payload") if isinstance(meta, dict) else None
            if not isinstance(pl, dict):
                continue
            src = pl.get("source") if isinstance(pl.get("source"), dict) else {}
            sub = src.get("subagent") if isinstance(src.get("subagent"), dict) else {}
            tspawn = sub.get("thread_spawn") if isinstance(sub.get("thread_spawn"), dict) else {}
            p_thread = str(tspawn.get("parent_thread_id") or pl.get("parent_thread_id") or "")
            aid = str(pl.get("id") or "")
            if p_thread != parent_sid or not aid:
                continue
            agent_path = str(tspawn.get("agent_path") or "")
            task_leaf = agent_path.rsplit("/", 1)[-1] if agent_path else ""
            nickname = str(tspawn.get("agent_nickname") or "")
            role = str(tspawn.get("agent_role") or "")
            desc = f"{nickname} ({task_leaf})" if (nickname and task_leaf) else (task_leaf or nickname or aid[:8])
            found[aid] = {
                "agentId": aid,
                "path": fpath,
                "agentType": role or "codex-subagent",
                "description": desc,
                "taskName": task_leaf,
                "spawnDepth": int(tspawn.get("depth") or 1),
                "startedAt": pl.get("timestamp"),
            }
    if len(_CODEX_SUBAGENT_INDEX_CACHE) > 256:
        _CODEX_SUBAGENT_INDEX_CACHE.clear()
    _CODEX_SUBAGENT_INDEX_CACHE[cache_key] = (now, found)
    return found


def list_codex_subagents(jsonl: str | None, alive: bool = True, now: float | None = None) -> list[dict]:
    """Subagents spawned by a Codex session (`spawn_agent`), newest activity first."""
    if not jsonl or not os.path.isfile(jsonl):
        return []
    now = time.time() if now is None else now
    facts = _scan("codex-sub-parent", jsonl, _codex_sub_parent_wanted, _codex_sub_parent_fold) or {}
    if not facts.get("hasSpawn"):
        return []
    parent_sid = str(facts.get("parentSid") or "")
    if not parent_sid:
        m = re.search(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl$", os.path.basename(jsonl))
        parent_sid = m.group(1) if m else ""
    if not parent_sid:
        return []
    sessions_root = _find_codex_sessions_root(jsonl)
    if not sessions_root or not os.path.isdir(sessions_root):
        return []
    rollouts = _codex_subagent_rollouts(sessions_root, parent_sid)
    if not rollouts:
        return []
    from .session_status import codex_status, codex_turn
    closed_ids: set[str] = set(facts.get("closed") or ())
    spawn_calls = list(facts.get("spawns") or [])
    rows: list[dict] = []
    for aid, info in rollouts.items():
        fpath = info["path"]
        try:
            st = os.stat(fpath)
            mtime, size = st.st_mtime, st.st_size
        except OSError:
            continue
        turn = codex_turn(fpath)
        if aid in closed_ids:
            status = "completed" if (turn and not turn.get("running")) else "stopped"
        elif turn is not None:
            if turn.get("running"):
                if not alive or (now - mtime) > 600:
                    status = "stopped"
                else:
                    status = "running"
            else:
                status = "completed"
        else:
            status = "running" if (alive and (now - mtime) < 120) else "stopped"
        tool_use_id = ""
        for sp in spawn_calls:
            if sp.get("taskName") and sp["taskName"] == info.get("taskName"):
                tool_use_id = str(sp.get("toolUseId") or "")
                break
        rows.append({
            "agentId": aid,
            "agentType": info["agentType"],
            "description": info["description"],
            "toolUseId": tool_use_id,
            "spawnDepth": info["spawnDepth"],
            "status": status,
            "startedAt": info.get("startedAt"),
            "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime)),
            "bytes": size,
            "statusLine": codex_status(fpath),
        })
    rows.sort(key=lambda r: r.get("updatedAt") or r.get("startedAt") or "", reverse=True)
    return rows


def codex_subagent_history(parent_jsonl: str | None, agent_id: str, limit: int = 200, offset: int = 0) -> dict | None:
    """Read-only transcript messages of one Codex subagent."""
    if not parent_jsonl or not os.path.isfile(parent_jsonl) or not TASK_ID_RE.match(agent_id or ""):
        return None
    rows = list_codex_subagents(parent_jsonl, alive=True)
    if not any(r.get("agentId") == agent_id for r in rows):
        return None
    facts = _scan("codex-sub-parent", parent_jsonl, _codex_sub_parent_wanted, _codex_sub_parent_fold) or {}
    parent_sid = str(facts.get("parentSid") or "")
    if not parent_sid:
        m = re.search(r"([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\.jsonl$", os.path.basename(parent_jsonl))
        parent_sid = m.group(1) if m else ""
    sessions_root = _find_codex_sessions_root(parent_jsonl)
    info = (_codex_subagent_rollouts(sessions_root, parent_sid) if (sessions_root and parent_sid) else {}).get(agent_id)
    if not info or not os.path.isfile(info["path"]):
        return None
    from .sessions.codex_history import parse_codex_history
    all_msgs = parse_codex_history(info["path"], 0, 0)
    total = len(all_msgs)
    end = max(0, total - max(0, int(offset)))
    start = max(0, end - int(limit)) if int(limit) > 0 else 0
    return {"messages": all_msgs[start:end], "hasMore": start > 0, "total": total}


# ------------------------------------------------------------ Antigravity CLI
#
# Antigravity CLI (agy) exports step JSONL under
# ``~/.gemini/antigravity-cli/brain/<sid>/.system_generated/logs/transcript.jsonl``
# and writes background task logs next to it under ``../tasks/task-<N>.log``:
#
# * planner call: ``PLANNER_RESPONSE`` carrying ``run_command`` (with
#   ``CommandLine``, ``toolSummary``, ``IsDaemon``), ``manage_task``,
#   ``invoke_subagent``, ``send_message``, or ``manage_subagents``;
# * task start: ``GENERIC`` with ``Tool is running as a background task with task id: <sid>/task-<N>``;
# * task end: ``SYSTEM_MESSAGE`` with ``Task id "<sid>/task-<N>" finished with result:``
#   or ``was canceled with result:`` (or server-restart stop notice).

_AGY_BG_START_RE = re.compile(
    r"Tool is running as a background task with task id:\s*([^\s]+)\n"
    r"Task Description:\s*([\s\S]*?)(?:\nTask logs are available at:\s*file://([^\s]+))?(?:\nLog output:|\Z)"
)
_AGY_BG_FINISH_RE = re.compile(
    r'Task id "([^"]+)" (finished|was canceled|was cancelled|failed) with result:\s*([\s\S]*)'
)
_AGY_EXIT_CODE_RE = re.compile(r"Command exited with code (-?\d+)")
_AGY_SUBAGENT_CREATED_RE = re.compile(r"Created the following subagent:\s*(\{[\s\S]*?\})")
_AGY_SENDER_UUID_RE = re.compile(r"\[Message\]\s+timestamp=\S+\s+sender=([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\b")
_AGY_RESTART_STOP_NOTICE = "All your subagents and background tasks have been stopped"


def _agy_short_task_id(raw_id: str) -> str:
    short = str(raw_id or "").strip().rsplit("/", 1)[-1]
    return short if TASK_ID_RE.match(short) else ""


def _agy_decode_args(raw_args) -> dict:
    if not isinstance(raw_args, dict):
        return {}
    out = {}
    for k, v in raw_args.items():
        if isinstance(v, str):
            try:
                out[k] = json.loads(v)
            except ValueError:
                out[k] = v
        else:
            out[k] = v
    return out


def _agy_truthy(val) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in {"1", "true", "yes", "on"}


def _agy_wanted(line: bytes) -> bool:
    return (
        b"run_command" in line
        or b"background task" in line
        or b"Task id " in line
        or b"manage_task" in line
        or b"invoke_subagent" in line
        or b"Created the following subagent" in line
        or b"manage_subagents" in line
        or b"send_message" in line
        or b"sender=" in line
        or b"background tasks have been stopped" in line
    )


def _agy_fold(facts: dict, record: dict) -> None:
    ntype = str(record.get("type") or "").upper()
    ts = record.get("created_at") or record.get("timestamp")
    step_idx = record.get("step_index")
    pending_cmds: dict = facts.setdefault("_pending_cmds", {})
    by_cmd: dict = facts.setdefault("_by_cmd", {})
    pending_subs: list = facts.setdefault("_pending_subs", [])
    tasks: dict = facts.setdefault("tasks", {})
    subagents: dict = facts.setdefault("subagents", {})

    if ntype == "PLANNER_RESPONSE":
        calls = record.get("tool_calls") or []
        if not isinstance(calls, list):
            return
        for offset, call in enumerate(calls):
            if not isinstance(call, dict):
                continue
            cname = str(call.get("name") or "")
            args = _agy_decode_args(call.get("args"))
            if cname == "run_command":
                cmd = str(args.get("CommandLine") or "")
                meta = {
                    "command": cmd,
                    "description": str(args.get("toolSummary") or ""),
                    "isDaemon": _agy_truthy(args.get("IsDaemon")),
                    "ts": ts,
                }
                if isinstance(step_idx, int):
                    pending_cmds[step_idx + 1 + offset] = meta
                norm = " ".join(cmd.split())
                if norm:
                    by_cmd[norm] = meta
                while len(pending_cmds) > _MAX_CMDS:
                    pending_cmds.pop(next(iter(pending_cmds)))
                while len(by_cmd) > _MAX_CMDS:
                    by_cmd.pop(next(iter(by_cmd)))
            elif cname == "manage_task":
                if str(args.get("Action") or "").lower() == "kill":
                    tid = _agy_short_task_id(str(args.get("TaskId") or ""))
                    if tid and tid in tasks and tasks[tid].get("status", "running") == "running":
                        tasks[tid]["status"] = "killed"
                        tasks[tid]["endedAt"] = ts
            elif cname == "invoke_subagent":
                pending_subs.append({
                    "agentType": str(args.get("TypeName") or "subagent"),
                    "description": str(args.get("Role") or args.get("TypeName") or "Subagent"),
                    "toolUseId": f"step:{step_idx}:tool:{offset}" if step_idx is not None else "",
                    "ts": ts,
                })
                if len(pending_subs) > 64:
                    del pending_subs[:-64]
            elif cname == "send_message":
                recipient = str(args.get("Recipient") or "").strip()
                if recipient in subagents:
                    subagents[recipient]["status"] = "running"
                    subagents[recipient]["updatedAt"] = ts
            elif cname == "manage_subagents":
                act = str(args.get("Action") or "").lower()
                if act == "kill_all":
                    for sa in subagents.values():
                        if sa.get("status") == "running":
                            sa["status"] = "killed"
                            sa["updatedAt"] = ts
                elif act == "kill":
                    cids = args.get("ConversationIds")
                    if isinstance(cids, list):
                        for cid in cids:
                            cid_s = str(cid or "").strip()
                            if cid_s in subagents and subagents[cid_s].get("status") == "running":
                                subagents[cid_s]["status"] = "killed"
                                subagents[cid_s]["updatedAt"] = ts
        return

    content = record.get("content")
    if not isinstance(content, str) or not content:
        return

    if ntype == "GENERIC":
        m = _AGY_BG_START_RE.search(content)
        if m:
            full_id, desc_cmd, log_path = m.group(1), (m.group(2) or "").strip(), (m.group(3) or "").strip()
            tid = _agy_short_task_id(full_id)
            if tid:
                meta = (pending_cmds.get(step_idx) if isinstance(step_idx, int) else None) or by_cmd.get(" ".join(desc_cmd.split())) or {}
                cmd = meta.get("command") or desc_cmd
                row = tasks.setdefault(tid, {})
                row["fullTaskId"] = full_id
                row["startedAt"] = meta.get("ts") or ts
                row["command"] = cmd
                row["description"] = meta.get("description") or ""
                row["isDaemon"] = bool(meta.get("isDaemon", False))
                row.setdefault("status", "running")
                if log_path:
                    row["outputFile"] = log_path
            return

        sm = _AGY_SUBAGENT_CREATED_RE.search(content)
        if sm:
            try:
                info = json.loads(sm.group(1))
            except ValueError:
                info = {}
            cid = str(info.get("conversationId") or "").strip()
            if cid:
                spec = pending_subs.pop(0) if pending_subs else {}
                uri = str(info.get("logAbsoluteUri") or "")
                tpath = uri[len("file://"):] if uri.startswith("file://") else ""
                subagents[cid] = {
                    "agentId": cid,
                    "agentType": spec.get("agentType") or "subagent",
                    "description": spec.get("description") or cid[:8],
                    "toolUseId": spec.get("toolUseId") or "",
                    "status": "running",
                    "startedAt": spec.get("ts") or ts,
                    "updatedAt": ts,
                    "transcriptPath": tpath,
                }
            return

    if ntype == "SYSTEM_MESSAGE":
        if _AGY_RESTART_STOP_NOTICE in content:
            for t in tasks.values():
                if t.get("status", "running") == "running":
                    t["status"] = "stopped"
                    t["endedAt"] = ts
            for sa in subagents.values():
                if sa.get("status") == "running":
                    sa["status"] = "stopped"
                    sa["updatedAt"] = ts
            return

        fm = _AGY_BG_FINISH_RE.search(content)
        if fm:
            tid = _agy_short_task_id(fm.group(1))
            verb = fm.group(2).lower()
            body = fm.group(3) or ""
            if tid:
                row = tasks.setdefault(tid, {"startedAt": ts, "command": "", "description": "", "isDaemon": False})
                row["endedAt"] = ts
                if "cancel" in verb:
                    row["status"] = "killed"
                    row["summary"] = "Canceled"
                else:
                    em = _AGY_EXIT_CODE_RE.search(body)
                    code = int(em.group(1)) if em else (1 if verb == "failed" else 0)
                    row["status"] = "completed" if code == 0 else "failed"
                    row["exitCode"] = code if em else None
                    row["summary"] = f"(exit code {code})" if em else body.strip().splitlines()[0][:120] if body.strip() else ""
            return

        um = _AGY_SENDER_UUID_RE.search(content)
        if um:
            sender = um.group(1)
            if sender in subagents:
                subagents[sender]["status"] = "completed"
                subagents[sender]["updatedAt"] = ts


def _resolve_agy_task_log(jsonl: str, task_id: str, hinted: str = "") -> str | None:
    """Locate ``../tasks/<task_id>.log`` within the same Antigravity ``.system_generated`` root."""
    if not jsonl or not TASK_ID_RE.match(task_id or ""):
        return None
    sys_gen = os.path.dirname(os.path.dirname(os.path.abspath(jsonl)))
    tasks_root = os.path.realpath(os.path.join(sys_gen, "tasks"))
    candidates = [os.path.join(tasks_root, f"{task_id}.log")]
    if hinted:
        candidates.insert(0, hinted)
    for cand in candidates:
        real = os.path.realpath(cand)
        if real.startswith(tasks_root + os.sep) and os.path.isfile(real):
            return real
    return None


def list_agy_background(jsonl: str | None, alive: bool = True, pid: int = 0) -> list[dict]:
    """Background commands of an Antigravity CLI session, newest first."""
    if not jsonl or not os.path.isfile(jsonl):
        return []
    facts = _scan("agy-bg", jsonl, _agy_wanted, _agy_fold) or {}
    rows = []
    for tid, t in (facts.get("tasks") or {}).items():
        if not t.get("startedAt"):
            continue
        path = _resolve_agy_task_log(jsonl, tid, str(t.get("outputFile") or ""))
        size = mtime = None
        if path:
            try:
                st = os.stat(path)
                size, mtime = st.st_size, st.st_mtime
            except OSError:
                pass
        rows.append({
            "taskId": tid,
            "status": t.get("status") or "running",
            "command": t.get("command", ""),
            "description": t.get("description", ""),
            "isDaemon": bool(t.get("isDaemon", False)),
            "summary": t.get("summary", ""),
            "exitCode": t.get("exitCode"),
            "startedAt": t.get("startedAt"),
            "endedAt": t.get("endedAt"),
            "outputBytes": size,
            "outputAt": mtime,
            "hasOutput": bool(path),
        })
    rows.sort(key=lambda r: r["startedAt"] or "", reverse=True)
    if not alive:
        for r in rows:
            if r["status"] == "running":
                r["status"] = "stopped"
    elif pid:
        direct_kids = _thread_child_pids(pid)
        if direct_kids is not None:
            running_rows = [r for r in rows if r["status"] == "running"]
            if len(direct_kids) == 0:
                for r in running_rows:
                    r["status"] = "stopped"
            elif len(direct_kids) < len(running_rows):
                desc = descendant_cmdlines(pid) or []
                blob = "\n".join(" ".join(k.split()) for k in desc)
                matched = []
                unmatched = []
                for r in running_rows:
                    probe = _probe(r["command"])
                    if len(probe) >= 8 and probe in blob:
                        matched.append(r)
                    else:
                        unmatched.append(r)
                keep_ids = {r["taskId"] for r in matched[:len(direct_kids)]}
                remaining = max(0, len(direct_kids) - len(keep_ids))
                unmatched.sort(key=lambda r: (r["outputAt"] or 0.0, r["startedAt"] or ""), reverse=True)
                for r in unmatched[:remaining]:
                    keep_ids.add(r["taskId"])
                for r in running_rows:
                    if r["taskId"] not in keep_ids:
                        r["status"] = "stopped"
    return rows[:100]


def read_agy_output(jsonl: str | None, task_id: str, tail: int = 16 * 1024) -> dict | None:
    """Last ``tail`` bytes of an Antigravity background task log."""
    if not jsonl or not os.path.isfile(jsonl):
        return None
    short_id = _agy_short_task_id(task_id)
    if not short_id:
        return None
    facts = _scan("agy-bg", jsonl, _agy_wanted, _agy_fold) or {}
    t = (facts.get("tasks") or {}).get(short_id)
    if not t or not t.get("startedAt"):
        return None
    path = _resolve_agy_task_log(jsonl, short_id, str(t.get("outputFile") or ""))
    if not path:
        return {"text": "", "size": 0, "truncated": False, "missing": True}
    tail = max(1, min(int(tail), MAX_TAIL))
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        f.seek(max(0, size - tail))
        data = f.read(tail)
    return {"text": data.decode("utf-8", errors="replace"), "size": size, "truncated": size > tail, "missing": False}


def _resolve_agy_subagent_transcript(parent_jsonl: str, agent_id: str, hinted: str = "") -> str | None:
    if not parent_jsonl or not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", agent_id or ""):
        return None
    # parent_jsonl = <root>/brain/<parent_sid>/.system_generated/logs/transcript.jsonl
    brain_root = os.path.realpath(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(parent_jsonl))))))
    expected = os.path.join(brain_root, agent_id, ".system_generated", "logs", "transcript.jsonl")
    for cand in ([hinted, expected] if hinted else [expected]):
        real = os.path.realpath(cand)
        if real.startswith(brain_root + os.sep) and os.path.isfile(real):
            return real
    return None


def list_agy_subagents(jsonl: str | None, alive: bool = True, now: float | None = None) -> list[dict]:
    """Subagents spawned by an Antigravity CLI session, newest activity first."""
    if not jsonl or not os.path.isfile(jsonl):
        return []
    now = time.time() if now is None else now
    facts = _scan("agy-bg", jsonl, _agy_wanted, _agy_fold) or {}
    subagents = facts.get("subagents") or {}
    if not subagents:
        return []
    # <root>/brain/<sid>/.system_generated/logs/transcript.jsonl -> <root>/presence/<cid>.lock
    parent_sid_match = re.search(r"/brain/([0-9a-fA-F-]{36})/", os.path.abspath(jsonl))
    parent_sid = parent_sid_match.group(1) if parent_sid_match else ""
    agy_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(jsonl))))))
    presence_dir = os.path.join(agy_root, "presence")
    rows = []
    for cid, sa in subagents.items():
        tpath = _resolve_agy_subagent_transcript(jsonl, cid, str(sa.get("transcriptPath") or ""))
        size = 0
        mtime = None
        if tpath:
            try:
                st = os.stat(tpath)
                size, mtime = st.st_size, st.st_mtime
            except OSError:
                pass
        status = sa.get("status") or "running"
        has_lock = os.path.isfile(os.path.join(presence_dir, f"{cid}.lock"))
        if status == "running":
            if not alive and not has_lock:
                status = "stopped"
            elif not has_lock and mtime is not None and (now - mtime) > 600:
                status = "stopped"
        updated_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime)) if mtime else sa.get("updatedAt")
        raw_tool_id = str(sa.get("toolUseId") or "")
        if raw_tool_id and parent_sid and not raw_tool_id.startswith("agy:"):
            raw_tool_id = f"agy:{parent_sid}:{raw_tool_id}"
        rows.append({
            "agentId": cid,
            "agentType": sa.get("agentType") or "subagent",
            "description": sa.get("description") or cid[:8],
            "toolUseId": raw_tool_id,
            "spawnDepth": 1,
            "status": status,
            "startedAt": sa.get("startedAt"),
            "updatedAt": updated_iso,
            "bytes": size,
            "statusLine": None,
        })
    rows.sort(key=lambda r: r.get("updatedAt") or r.get("startedAt") or "", reverse=True)
    return rows


def agy_subagent_history(parent_jsonl: str | None, agent_id: str, limit: int = 200, offset: int = 0) -> dict | None:
    """Read-only transcript messages of one Antigravity subagent."""
    if not parent_jsonl or not os.path.isfile(parent_jsonl):
        return None
    facts = _scan("agy-bg", parent_jsonl, _agy_wanted, _agy_fold) or {}
    sa = (facts.get("subagents") or {}).get(agent_id)
    if not sa:
        return None
    tpath = _resolve_agy_subagent_transcript(parent_jsonl, agent_id, str(sa.get("transcriptPath") or ""))
    if not tpath:
        return {"messages": [], "hasMore": False, "total": 0}
    from .agent_bridge.agy import _record_messages
    messages = _record_messages(tpath, agent_id)
    total = len(messages)
    end = max(0, total - max(0, int(offset)))
    start = max(0, end - int(limit)) if int(limit) > 0 else 0
    return {"messages": messages[start:end], "hasMore": start > 0, "total": total}
