"""Headless Claude Code sessions for MOSS (no TUI, no tmux input simulation).

Each turn runs one short-lived ``claude -p [--resume <sid>] "<msg>"
--output-format stream-json --verbose`` subprocess.  Claude writes its own
rollout jsonl under the owner's CLAUDE_CONFIG_DIR/projects/<slug>/<sid>.jsonl,
so history reuses the existing Claude parse pipeline untouched.  The tmux-based
Claude path is deliberately left alone -- headless sessions are identified by a
persistent known-marker (claude's own discover relies on daemon roster + live
PIDs, so a finished exec process would otherwise become invisible).

Registry (json file) only tracks *running* exec processes so interrupt() can
find them; finished processes are pruned.
"""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

_SESSION_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_RUNTIME_DIR = Path("/tmp/moss_claude_headless")
_KNOWN = _RUNTIME_DIR / "known_headless.json"
_REGISTRY = _RUNTIME_DIR / "registry.json"
_HISTORY_DIR = Path(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))) / "claude-headless-history"
_LOCK = threading.Lock()
_HISTORY_LOCK = threading.Lock()

_EXEC_TIMEOUT = float(os.environ.get("MOSS_CLAUDE_EXEC_TIMEOUT", "7200"))


def _load_known() -> dict:
    try:
        return json.loads(_KNOWN.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _mark_known_headless(session_id: str, meta: dict) -> None:
    try:
        _RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            known = _load_known()
            known[session_id] = {**meta, "created": time.time()}
            _KNOWN.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
    except OSError:
        logger.warning("cannot persist claude known_headless marker", exc_info=True)


def _load_registry() -> dict:
    try:
        return json.loads(_REGISTRY.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_registry(data: dict) -> None:
    try:
        _RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        _REGISTRY.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        logger.warning("cannot write claude headless registry", exc_info=True)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False
    except Exception:
        return False


def _prune_dead() -> None:
    with _LOCK:
        data = _load_registry()
        changed = False
        for sid in list(data):
            pid = data[sid].get("pid")
            if pid and not _pid_alive(pid):
                del data[sid]
                changed = True
        if changed:
            _save_registry(data)


def running_pid(session_id: str) -> int | None:
    _prune_dead()
    with _LOCK:
        entry = _load_registry().get(session_id) or {}
    pid = entry.get("pid")
    return pid if pid and _pid_alive(pid) else None


def register_running(session_id: str, pid: int, meta: dict) -> None:
    with _LOCK:
        data = _load_registry()
        data[session_id] = {"pid": pid, "started": time.time(), **meta}
        _save_registry(data)


def clear_running(session_id: str) -> None:
    with _LOCK:
        data = _load_registry()
        if session_id in data:
            del data[session_id]
            _save_registry(data)


# ---------------------------------------------------------------------------
# session detection
# ---------------------------------------------------------------------------
def is_headless_session(session_id: str) -> bool:
    try:
        return session_id in _load_known()
    except Exception:
        return False


def headless_session_meta(session_id: str) -> dict:
    _prune_dead()
    with _LOCK:
        known = _load_known()
        if session_id in known:
            return dict(known[session_id])
        data = _load_registry()
        return dict(data.get(session_id) or {})


def set_session_model(session_id: str, model: str) -> bool:
    """Persist a model preference; the next turn will run with this model."""
    with _LOCK:
        known = _load_known()
        if session_id not in known:
            return False
        known[session_id]["model"] = (model or "").strip()
        try:
            _KNOWN.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
        except OSError:
            logger.warning("cannot persist model switch for %s", session_id, exc_info=True)
            return False
        return True


def list_known_sessions() -> dict:
    """All durable headless sessions (sid -> meta), for discovery injection."""
    return _load_known()


def forget_session(session_id: str) -> None:
    """Remove a headless session from the durable known-marker."""
    with _LOCK:
        known = _load_known()
        if session_id in known:
            del known[session_id]
            try:
                _KNOWN.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
            except OSError:
                logger.warning("cannot persist claude known_headless removal", exc_info=True)


def adopt_session(session_id: str, meta: dict) -> None:
    """Mark an existing claude session as headless.

    Used when converting a TUI session to headless mode: the TUI process has
    already been torn down (flushing its jsonl) and later turns route through
    ``claude -p --resume <sid>``.
    """
    _mark_known_headless(session_id, meta)


def _claude_cli() -> str:
    from ..paths import find_claude_bin
    return os.environ.get("CLAUDE_CODE_EXECUTABLE") or find_claude_bin() or "claude"


def _exec_env(owner_user_id: str, cwd: str, model: str | None = None) -> dict:
    from ..agent_secrets import launch_env

    env = dict(os.environ)
    # A headless turn is not a tmux pane. If MOSS itself was launched from inside
    # tmux, inherited TMUX/TMUX_PANE make the SessionStart hook bind this
    # session to MOSS's launcher pane, stealing that pane (and its Remote tab)
    # from the session really running there.
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    owner_env: dict[str, str] = {}
    try:
        owner_env = launch_env(owner_user_id, "claude", cwd or "/")
    except Exception as exc:  # noqa: BLE001
        logger.warning("launch_env(claude) failed, using bare env: %s", exc)
    is_system_mode = owner_env.get("MOSS_CONFIG_MODE") == "system"
    if owner_user_id and not is_system_mode:
        # Same rule as tmux launches: an isolated owner session authenticates with its
        # own apiKeyHelper, never with the operator's token from MOSS's env.
        env.pop("ANTHROPIC_AUTH_TOKEN", None)
        env.pop("ANTHROPIC_API_KEY", None)
    if is_system_mode:
        # Strip any agent_homes config redirects inherited from ~/.moss/env.sh
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.pop("ANTHROPIC_CONFIG_DIR", None)
    env.update(owner_env)
    if model:
        env["ANTHROPIC_MODEL"] = model
    if owner_user_id:
        env.setdefault("MOSS_OWNER_USER_ID", owner_user_id)
    return env


def _read_stream_events(proc: subprocess.Popen, handler, diagnostic=None) -> None:
    """Feed stream-json stdout to ``handler`` and retain non-JSON diagnostics."""
    if not proc.stdout:
        return
    for raw in proc.stdout:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            if diagnostic is not None:
                diagnostic(str(raw)[:1000])
            continue
        handler(obj)
        if obj.get("type") == "result":
            return


def _safe_startup_error(lines: list[str]) -> str:
    """Return a bounded diagnostic without accidentally returning credentials."""
    text = " | ".join(lines[-4:]).strip()
    text = re.sub(r"(?:sk|moss-mcp)-[A-Za-z0-9_-]+", "<redacted>", text)
    return text[:1500]


def _history_path(session_id: str) -> Path:
    return _HISTORY_DIR / f"{session_id}.jsonl"


def _append_history_event(session_id: str, event: dict) -> None:
    """Durably retain stream-json because Claude -p may not write a project JSONL."""
    if not _SESSION_ID_RE.fullmatch(session_id):
        return
    with _HISTORY_LOCK:
        _HISTORY_DIR.mkdir(parents=True, exist_ok=True)
        with _history_path(session_id).open("a", encoding="utf-8") as target:
            target.write(json.dumps(event, ensure_ascii=False) + "\n")
            target.flush()
            os.fsync(target.fileno())


def _user_event(text: str) -> dict:
    return {
        "type": "user",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "uuid": str(uuid.uuid4()),
        "message": {"role": "user", "content": text},
    }


def parse_headless_history(session_id: str, limit: int = 200, offset: int = 0) -> list[dict]:
    path = _history_path(session_id)
    if not path.is_file():
        return []
    from ..sessions.claude_history import _parse_single_jsonl_entry
    messages: list[dict] = []
    with path.open("r", encoding="utf-8", errors="replace") as source:
        for line in source:
            parsed = _parse_single_jsonl_entry(line)
            if isinstance(parsed, list):
                messages.extend(parsed)
            elif isinstance(parsed, dict):
                messages.append(parsed)
            try:
                event = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if event.get("type") == "result" and event.get("is_error"):
                errors = event.get("errors") or [event.get("result") or event.get("subtype") or "unknown error"]
                joined = "; ".join(map(str, errors))
                # A user interrupt (SIGINT mid tool call) ends the turn with an
                # internal diagnostic, not a real failure; say what happened.
                interrupted = "result_type=user" in joined or "interrupt" in joined.lower()
                messages.append({
                    "role": "assistant",
                    "parts": [{"type": "text", "text": "已中断" if interrupted else "[Claude headless error] " + joined}],
                    "timestamp": event.get("timestamp"),
                    "error": True,
                })
    end = len(messages) - max(0, offset)
    if end <= 0:
        return []
    start = 0 if limit <= 0 else max(0, end - limit)
    return messages[start:end]


def _mcp_allowed_tools(owner_user_id: str) -> list[str]:
    """Allow the user's configured MCP servers in headless mode.

    Claude Code blocks MCP tools behind an interactive permission prompt; in
    headless ``-p`` mode there is no TUI to approve, so without this every MCP
    call returns "you haven't granted it yet".  We read the owner's
    ``.claude.json`` (persisted, never rewritten by launch_env) and build
    ``mcp__<server>__*`` patterns so headless sessions can actually use the MCP
    servers the owner configured.
    """
    patterns: list[str] = []
    seen: set[str] = set()
    try:
        home = _claude_home_for_owner(owner_user_id)
        candidates: list[Path] = []
        if home:
            candidates.append(Path(home, ".claude.json"))
            if Path(home).name == ".claude":
                candidates.append(Path(home).parent / ".claude.json")
        for cfg_path in candidates:
            if not cfg_path.is_file():
                continue
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            servers = cfg.get("mcpServers") or {}
            for name in servers:
                if isinstance(name, str) and name:
                    pat = f"mcp__{name}__*"
                    if pat not in seen:
                        seen.add(pat)
                        patterns.append(pat)
    except Exception:  # noqa: BLE001
        pass
    return patterns


def _claude_home_for_owner(owner_user_id: str) -> str | None:
    from ..agent_secrets import owner_harness_home

    try:
        return owner_harness_home(owner_user_id, "claude")
    except Exception:
        return None

def create_session(
    owner_user_id: str,
    cwd: str,
    prompt: str | None = None,
    dangerous: bool = True,
    name: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> dict:
    """Run one `claude -p "<prompt>"` and capture the session id from system/init.

    The process runs in the background; we return once the session id is known.
    """
    cli = _claude_cli()
    prompt_text = (prompt or "").strip() or "（新会话）请确认你已就绪，不要执行任何操作。"
    # Put the prompt immediately after --print. --allowedTools accepts a
    # variadic value list in Claude 2.1 and otherwise consumes a trailing
    # positional prompt.
    cmd = [cli, "-p", prompt_text]
    # Claude Code 2.1 rejects --dangerously-skip-permissions under root before
    # emitting system/init. MOSS containers commonly run as root; the generated
    # owner settings already carry the non-interactive permission policy.
    if dangerous and os.geteuid() != 0:
        cmd.append("--dangerously-skip-permissions")
    # NOTE: do NOT pass --model here.  Explicitly requesting claude-opus-4-6
    # via --model hangs on the ebill gateway (it returns system/init then never
    # produces a reply), while the same model as the settings default works.
    # The chosen model is stored in the known-marker and applied from the first
    # send() via --model, which is verified to work for non-default models.
    cmd += ["--output-format", "stream-json", "--verbose"]
    env = _exec_env(owner_user_id, cwd, model)
    if env.get("MOSS_CLAUDE_SETTINGS_OVERLAY") and os.path.isfile(env["MOSS_CLAUDE_SETTINGS_OVERLAY"]):
        cmd += ["--settings", env["MOSS_CLAUDE_SETTINGS_OVERLAY"]]
    if env.get("MOSS_CLAUDE_MCP_OVERLAY") and os.path.isfile(env["MOSS_CLAUDE_MCP_OVERLAY"]):
        cmd += ["--mcp-config", env["MOSS_CLAUDE_MCP_OVERLAY"]]
    for pattern in _mcp_allowed_tools(owner_user_id):
        cmd += ["--allowedTools", pattern]
    if api_key:
        env["ANTHROPIC_AUTH_TOKEN"] = api_key

    session_id_holder: dict = {"sid": None, "diagnostics": [], "events": [], "persist": False}

    def handler(obj: dict) -> None:
        # Enable persistence inside the sole stdout-reader thread. Doing this in
        # create_session after observing sid races with fast assistant/result
        # events and can drop the first turn.
        sid = obj.get("session_id") or obj.get("sessionId")
        valid_sid = str(sid) if sid and _SESSION_ID_RE.fullmatch(str(sid)) else None
        if valid_sid and not session_id_holder["persist"]:
            session_id_holder["sid"] = valid_sid
            _append_history_event(valid_sid, _user_event(prompt_text))
            for buffered in session_id_holder["events"]:
                _append_history_event(valid_sid, buffered)
            session_id_holder["events"].clear()
            session_id_holder["persist"] = True
        if session_id_holder["persist"] and session_id_holder["sid"]:
            _append_history_event(session_id_holder["sid"], obj)
        else:
            session_id_holder["events"].append(obj)

    def diagnostic(line: str) -> None:
        session_id_holder["diagnostics"].append(line)

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd or "/",
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"claude -p failed to start: {exc}"}

    t = threading.Thread(target=_read_stream_events, args=(proc, handler, diagnostic), daemon=True)
    t.start()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if session_id_holder["sid"]:
            break
        if proc.poll() is not None and not session_id_holder["sid"]:
            break
        time.sleep(0.2)

    sid = session_id_holder["sid"]
    if not sid:
        if proc.poll() is None:
            proc.kill()
        detail = _safe_startup_error(session_id_holder["diagnostics"])
        error = "claude -p did not produce a session id"
        if detail:
            error += f": {detail}"
        return {"success": False, "error": error}

    _mark_known_headless(
        session_id := sid,
        {"name": name or f"claude-headless-{sid[:6]}", "cwd": cwd or "", "owner": owner_user_id, "dangerous": bool(dangerous), "model": model or ""},
    )
    register_running(
        sid,
        proc.pid,
        {"name": name or f"claude-headless-{sid[:6]}", "cwd": cwd or "", "owner": owner_user_id, "dangerous": bool(dangerous), "createOnly": True},
    )
    threading.Thread(target=_wait_and_clear, args=(proc, sid), daemon=True).start()
    return {"success": True, "sessionId": sid, "headless": True, "pid": proc.pid}


def _running_meta(session_id: str) -> dict:
    """Registry entry for the currently running process (may be empty)."""
    _prune_dead()
    with _LOCK:
        data = _load_registry()
        return dict(data.get(session_id) or {})


def send_message(
    session_id: str,
    message: str,
    owner_user_id: str,
    cwd: str | None = None,
    dangerous: bool = True,
    model: str | None = None,
    api_key: str | None = None,
) -> dict:
    """Dispatch one headless turn via `claude -p --resume <sid> "<msg>"`."""
    if not message or not message.strip():
        return {"success": False, "error": "empty message"}
    if queued_count(session_id) and running_pid(session_id) is None:
        # Keep FIFO order while a just-finished turn hands over to the queue.
        _enqueue(session_id, {"message": message.strip(), "owner": owner_user_id, "cwd": cwd,
                              "dangerous": dangerous, "model": model, "api_key": api_key})
        _drain_queue(session_id)
        return {"success": True, "headless": True, "accepted": True, "queued": True, "queuePosition": queued_count(session_id)}
    if running_pid(session_id):
        # A create() turn that never produced a reply (cold claude startup can
        # stall on a loaded box) must not block sends forever.  The rollout is
        # durable, so replacing the stuck create process with a fresh resume
        # process is safe and keeps the session usable.
        meta = _running_meta(session_id)
        if meta.get("createOnly") and (time.time() - float(meta.get("started") or 0)) > 30:
            kill_session(session_id)
            time.sleep(0.5)
        else:
            # Chat-app semantics: a message sent mid-turn waits its turn instead
            # of bouncing. The queue drains in order when the running turn ends.
            position = _enqueue(session_id, {
                "message": message.strip(), "owner": owner_user_id, "cwd": cwd,
                "dangerous": dangerous, "model": model, "api_key": api_key,
            })
            return {"success": True, "headless": True, "accepted": True, "queued": True, "queuePosition": position}
    return _dispatch(session_id, message, owner_user_id, cwd, dangerous, model, api_key)


def _dispatch(
    session_id: str,
    message: str,
    owner_user_id: str,
    cwd: str | None,
    dangerous: bool,
    model: str | None,
    api_key: str | None,
) -> dict:
    cli = _claude_cli()
    # Keep the prompt before variadic --allowedTools values (see create).
    cmd = [cli, "-p", message.strip(), "--resume", session_id]
    if dangerous and os.geteuid() != 0:
        cmd.append("--dangerously-skip-permissions")
    if model:
        cmd += ["--model", model]
    cmd += ["--output-format", "stream-json", "--verbose"]
    env = _exec_env(owner_user_id, cwd or "", model)
    if env.get("MOSS_CLAUDE_SETTINGS_OVERLAY") and os.path.isfile(env["MOSS_CLAUDE_SETTINGS_OVERLAY"]):
        cmd += ["--settings", env["MOSS_CLAUDE_SETTINGS_OVERLAY"]]
    if env.get("MOSS_CLAUDE_MCP_OVERLAY") and os.path.isfile(env["MOSS_CLAUDE_MCP_OVERLAY"]):
        cmd += ["--mcp-config", env["MOSS_CLAUDE_MCP_OVERLAY"]]
    for pattern in _mcp_allowed_tools(owner_user_id):
        cmd += ["--allowedTools", pattern]
    if api_key:
        env["ANTHROPIC_AUTH_TOKEN"] = api_key

    meta = headless_session_meta(session_id)
    workdir = cwd or meta.get("cwd") or "/"
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=workdir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"claude -p --resume failed to start: {exc}"}

    register_running(
        session_id,
        proc.pid,
        {"name": meta.get("name") or session_id[:12], "cwd": workdir, "owner": owner_user_id, "dangerous": bool(dangerous), "model": model or meta.get("model") or ""},
    )
    threading.Thread(target=_reap, args=(proc, session_id, message.strip()), daemon=True).start()
    return {"success": True, "headless": True, "accepted": True, "pid": proc.pid}


def _wait_and_clear(proc: subprocess.Popen, session_id: str) -> None:
    """Wait for a create reader that already owns stdout."""
    try:
        proc.wait(timeout=_EXEC_TIMEOUT)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    finally:
        clear_running(session_id)
        _drain_queue(session_id)


def _reap(proc: subprocess.Popen, session_id: str, user_message: str = "") -> None:
    try:
        if user_message:
            _append_history_event(session_id, _user_event(user_message))
        _read_stream_events(proc, lambda obj: _append_history_event(session_id, obj))
        proc.wait(timeout=_EXEC_TIMEOUT)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    finally:
        clear_running(session_id)
        _drain_queue(session_id)


# Per-session FIFO of messages sent while a turn was running. Mirrored to disk
# so a MOSS restart resumes queued (not yet started) messages. Per-call API keys
# are never written out; queued turns use the owner's configured credentials.
_QUEUE: dict[str, list[dict]] = {}
_QUEUE_LOCK = threading.Lock()
_QUEUE_FILE = _HISTORY_DIR.parent / "claude-headless-queue.json"


def _save_queue_locked() -> None:
    try:
        _QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
        data = {sid: [{k: v for k, v in item.items() if k != "api_key"} for item in items]
                for sid, items in _QUEUE.items() if items}
        tmp = _QUEUE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, _QUEUE_FILE)
    except OSError:
        logger.warning("cannot persist claude headless queue", exc_info=True)


def _enqueue(session_id: str, item: dict) -> int:
    with _QUEUE_LOCK:
        queue = _QUEUE.setdefault(session_id, [])
        queue.append(item)
        _save_queue_locked()
        return len(queue)


def queued_count(session_id: str) -> int:
    with _QUEUE_LOCK:
        return len(_QUEUE.get(session_id) or [])


def clear_queue(session_id: str) -> int:
    with _QUEUE_LOCK:
        dropped = len(_QUEUE.pop(session_id, None) or [])
        if dropped:
            _save_queue_locked()
        return dropped


def _drain_queue(session_id: str) -> None:
    """Start the next queued message once the previous turn has fully exited."""
    with _QUEUE_LOCK:
        queue = _QUEUE.get(session_id) or []
        if not queue or running_pid(session_id):
            return
        item = queue.pop(0)
        if not queue:
            _QUEUE.pop(session_id, None)
        _save_queue_locked()
    result = _dispatch(
        session_id, item["message"], item.get("owner") or "", item.get("cwd"),
        bool(item.get("dangerous", True)), item.get("model"), item.get("api_key"),
    )
    if not result.get("success"):
        logger.warning("queued headless turn failed to start for %s: %s", session_id, result.get("error"))
        _drain_queue(session_id)


def resume_queues() -> int:
    """Reload the on-disk queue after a restart and start what can start.

    A turn still running from the old process has no reaper here, so each
    session waits for its pid to exit before the queue continues.
    """
    try:
        data = json.loads(_QUEUE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    with _QUEUE_LOCK:
        for sid, items in data.items():
            if _SESSION_ID_RE.fullmatch(str(sid)) and isinstance(items, list):
                valid = [i for i in items if isinstance(i, dict) and str(i.get("message") or "").strip()]
                if valid:
                    _QUEUE.setdefault(sid, [])[:0] = valid
        _save_queue_locked()
        sessions = list(_QUEUE)
    for sid in sessions:
        threading.Thread(target=_drain_when_idle, args=(sid,), daemon=True).start()
    return len(sessions)


def _drain_when_idle(session_id: str, poll: float = 5.0) -> None:
    # A turn started by the previous MOSS process has no reaper here; wait for
    # its pid to exit, then continue the queue.
    deadline = time.time() + _EXEC_TIMEOUT
    while running_pid(session_id) and time.time() < deadline:
        time.sleep(poll)
    _drain_queue(session_id)


def interrupt(session_id: str) -> bool:
    dropped = clear_queue(session_id)
    pid = running_pid(session_id)
    if not pid:
        return bool(dropped)
    try:
        os.kill(pid, signal.SIGINT)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass

    def _hard_kill() -> None:
        time.sleep(2)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
    threading.Thread(target=_hard_kill, daemon=True).start()
    return True


def kill_session(session_id: str) -> bool:
    pid = running_pid(session_id)
    if pid:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
    clear_running(session_id)
    return True
