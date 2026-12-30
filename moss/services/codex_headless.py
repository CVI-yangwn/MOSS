"""Headless Codex sessions for MOSS (no TUI, no tmux input simulation).

Each turn runs one short-lived ``codex exec [resume <sid>] "<message>" --json``
subprocess.  The process exits after the turn; Codex itself writes the rollout
JSONL under the owner's CODEX_HOME, so discovery and history reuse the existing
Codex jsonl pipeline untouched.  The tmux-based Codex path is deliberately left
alone -- headless sessions are identified by ``session_meta.source == "exec"``.

Registry (json file) only tracks *running* exec processes so interrupt() can
find them; finished processes are pruned.  Nothing here is on the hot path of
the tmux harness.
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

_RUNTIME_DIR = Path("/tmp/moss_codex_headless")
_REGISTRY = _RUNTIME_DIR / "registry.json"
_KNOWN = _RUNTIME_DIR / "known_headless.json"
_LOCK = threading.Lock()

# exec subprocess hard cap: agents can run long tasks; interrupt() is the
# primary stop, this is only a safety net.
_EXEC_TIMEOUT = float(os.environ.get("MOSS_CODEX_EXEC_TIMEOUT", "7200"))


def _runtime_dir() -> Path:
    return _RUNTIME_DIR


# ---------------------------------------------------------------------------
# registry (running processes only)
# ---------------------------------------------------------------------------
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
        logger.warning("cannot write codex headless registry", exc_info=True)


def _prune_dead() -> None:
    with _LOCK:
        data = _load_registry()
        changed = False
        for sid in list(data):
            pid = data[sid].get("pid")
            if pid and not _pid_alive(pid, str(data[sid].get("startTicks") or "")):
                del data[sid]
                changed = True
        if changed:
            _save_registry(data)


def _load_known() -> dict:
    try:
        return json.loads(_KNOWN.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _mark_known_headless(session_id: str, meta: dict) -> None:
    """Persist that a session id is headless so detection never depends on the
    rollout jsonl being fully written (create returns before session_meta is
    durable)."""
    try:
        _RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            known = _load_known()
            known[session_id] = {**meta, "created": time.time()}
            _KNOWN.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
    except OSError:
        logger.warning("cannot persist known_headless marker", exc_info=True)


def _proc_identity(pid: int) -> tuple[str, str] | None:
    """Return Linux process state/start ticks without misparsing spaced comm."""
    try:
        with open(f"/proc/{int(pid)}/stat", encoding="utf-8") as source:
            stat = source.read()
        # Field 2 is parenthesized and may itself contain spaces or ')'. The
        # state is the first field after its final closing parenthesis; start
        # time is field 22, i.e. tail index 19 when tail[0] is field 3.
        tail = stat[stat.rfind(")") + 2:].split()
        return (tail[0], tail[19]) if len(tail) > 19 else None
    except (OSError, ValueError):
        return None


def _pid_alive(pid: int, expected_start_ticks: str = "") -> bool:
    identity = _proc_identity(pid)
    if identity:
        state, start_ticks = identity
        if state == "Z" or (expected_start_ticks and start_ticks != expected_start_ticks):
            return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False
    except Exception:
        return False


def running_pid(session_id: str) -> int | None:
    _prune_dead()
    with _LOCK:
        entry = _load_registry().get(session_id) or {}
    pid = entry.get("pid")
    return pid if pid and _pid_alive(pid, str(entry.get("startTicks") or "")) else None


def register_running(session_id: str, pid: int, meta: dict) -> None:
    identity = _proc_identity(pid)
    with _LOCK:
        data = _load_registry()
        data[session_id] = {
            "pid": pid,
            "startTicks": identity[1] if identity else "",
            "started": time.time(),
            **meta,
        }
        _save_registry(data)


def clear_running(session_id: str, pid: int | None = None) -> None:
    with _LOCK:
        data = _load_registry()
        entry = data.get(session_id) or {}
        # A completed turn's reaper must not erase a newer turn that reused the
        # same session id after the old child became a zombie.
        if entry and (pid is None or entry.get("pid") == pid):
            del data[session_id]
            _save_registry(data)


# ---------------------------------------------------------------------------
# session detection
# ---------------------------------------------------------------------------
def _codex_home_for_owner(owner_user_id: str) -> str | None:
    from ..agent_secrets import owner_harness_home

    try:
        home = owner_harness_home(owner_user_id, "codex")
    except Exception:
        home = ""
    return home or None


def _session_jsonl(session_id: str, codex_home: str | None) -> str | None:
    """Locate the rollout jsonl for a codex session id (any of its homes)."""
    if not _SESSION_ID_RE.fullmatch(session_id):
        return None
    homes = [codex_home] if codex_home else []
    if not homes:
        # fall back to a scan of likely homes (including native ~/.codex)
        agent_homes = os.path.expanduser(os.environ.get("MOSS_AGENT_HOMES_DIR", "~/.moss/agent_homes"))
        homes = [os.path.expanduser("~/.codex"), *[str(p) for p in Path(agent_homes).glob("*/codex")]]
    for home in homes:
        if not home:
            continue
        for jsonl in Path(home, "sessions").rglob(f"*{session_id}*.jsonl"):
            return str(jsonl)
    return None


def is_headless_session(session_id: str, codex_home: str | None = None) -> bool:
    """True when the codex session was created by `codex exec` (headless).

    Three channels: known marker (set at create time, immune to jsonl write
    races), running registry, and the rollout jsonl's session_meta."""
    if _load_known().get(session_id):
        return True
    with _LOCK:
        if _load_registry().get(session_id):
            return True
    path = _session_jsonl(session_id, codex_home)
    if not path:
        return False
    try:
        with open(path, encoding="utf-8") as f:
            first = f.readline()
        meta = json.loads(first)
        payload = meta.get("payload", {})
        source = payload.get("source") or meta.get("source") or ""
        originator = payload.get("originator") or meta.get("originator") or ""
        return source == "exec" or originator == "codex_exec"
    except Exception:
        return False


def headless_session_meta(session_id: str, codex_home: str | None = None) -> dict:
    """Owner/cwd/dangerous info for a headless session.

    Prefers the durable known-marker (persisted at create time, survives the
    exec process exiting); falls back to the running registry for sessions
    created before the marker existed.
    """
    _prune_dead()
    with _LOCK:
        known = _load_known()
        if session_id in known:
            return dict(known[session_id])
        data = _load_registry()
        return dict(data.get(session_id) or {})


def forget_session(session_id: str) -> None:
    """Remove a headless session from the durable known-marker."""
    with _LOCK:
        known = _load_known()
        if session_id in known:
            del known[session_id]
            try:
                _KNOWN.write_text(json.dumps(known, ensure_ascii=False), encoding="utf-8")
            except OSError:
                logger.warning("cannot persist codex known_headless removal", exc_info=True)


def adopt_session(session_id: str, meta: dict) -> None:
    """Mark an existing codex session as headless.

    Used when converting a TUI session to headless mode: the TUI process has
    already been torn down (flushing its rollout jsonl) and later turns route
    through ``codex exec resume <sid>``.
    """
    _mark_known_headless(session_id, meta)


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


# ---------------------------------------------------------------------------
# exec helpers
# ---------------------------------------------------------------------------
def _codex_cli() -> str:
    from ..sessions.tooling import _which_tool
    return _which_tool("codex") or "codex"


def _exec_env(owner_user_id: str, cwd: str) -> dict:
    """Full env for `codex exec`: launch_env writes the owner's codex home and
    provides CODEX_HOME / CODEX_API_KEY / CODEX_BASE_URL / CODEX_MODEL."""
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
        owner_env = launch_env(owner_user_id, "codex", cwd or "/")
    except Exception as exc:  # noqa: BLE001
        logger.warning("launch_env(codex) failed, using bare env: %s", exc)
    if owner_env.get("MOSS_CONFIG_MODE") == "system":
        env.pop("CODEX_HOME", None)
        env.pop("CODEX_CONFIG_DIR", None)
    env.update(owner_env)
    if owner_user_id:
        env.setdefault("MOSS_OWNER_USER_ID", owner_user_id)
    # Codex reads its endpoint from owner config.toml. Keeping CODEX_BASE_URL in
    # the child environment lets the CLI's built-in provider override the
    # configured custom provider on some versions, dropping /v1 and calling
    # /responses. OPENAI_BASE_URL has the same override semantics.
    env.pop("CODEX_BASE_URL", None)
    env.pop("OPENAI_BASE_URL", None)
    return env


def create_session(
    owner_user_id: str,
    cwd: str,
    prompt: str | None = None,
    dangerous: bool = True,
    name: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> dict:
    """Run one `codex exec "<prompt>"` and wait for its rollout jsonl to appear.

    The exec process itself keeps running in the background (the model may
    continue with tools); we return as soon as the session id is durable, so
    create() is fast and the agent finishes the first turn asynchronously.
    """
    codex_home = _codex_home_for_owner(owner_user_id)
    cli = _codex_cli()
    cmd = [cli, "exec", "--skip-git-repo-check", "--dangerously-bypass-hook-trust"]
    if dangerous:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    if model:
        cmd += ["-m", model]
    cmd += ["--json"]
    # A session always needs at least one user message; use the prompt or a
    # minimal ready-check so the thread id is created immediately.
    prompt_text = (prompt or "").strip() or "（新会话）请确认你已就绪，不要执行任何操作。"
    cmd.append(prompt_text)

    env = _exec_env(owner_user_id, cwd)
    if model:
        env["CODEX_MODEL"] = model
    if api_key:
        env["CODEX_API_KEY"] = api_key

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
        return {"success": False, "error": f"codex exec failed to start: {exc}"}

    session_id, diagnostics = _wait_for_session_id(codex_home, proc, timeout=30)
    if not session_id:
        if proc.poll() is None:
            proc.kill()
        detail = " | ".join(diagnostics[-6:])[:1500]
        detail = re.sub(r"(?:sk|moss-mcp)-[A-Za-z0-9_-]+", "<redacted>", detail)
        return {"success": False, "error": f"codex exec did not produce a session id: {detail}"}

    register_running(
        session_id,
        proc.pid,
        {
            "name": name or f"codex-headless-{session_id[:6]}",
            "cwd": cwd or "",
            "owner": owner_user_id,
            "dangerous": bool(dangerous),
            "createOnly": True,
        },
    )
    _mark_known_headless(
        session_id,
        {"name": name or f"codex-headless-{session_id[:6]}", "cwd": cwd or "", "owner": owner_user_id, "dangerous": bool(dangerous), "model": model or ""},
    )
    # Persist the owner so session-level auth (can_write/can_manage) works
    # even before the rollout jsonl is durable.
    try:
        from ..ownership import bind_session_owner

        username = owner_user_id.split(":", 1)[-1] if ":" in owner_user_id else owner_user_id
        bind_session_owner(session_id, {"user_id": owner_user_id, "username": username})
    except Exception:  # noqa: BLE001
        logger.warning("failed to bind owner for headless session %s", session_id, exc_info=True)
    # Reap in background so we do not block; the rollout jsonl is written by codex.
    threading.Thread(target=_reap, args=(proc, session_id, False), daemon=True).start()
    return {"success": True, "sessionId": session_id, "headless": True, "pid": proc.pid}


def _wait_for_session_id(codex_home: str | None, proc: subprocess.Popen, timeout: float) -> tuple[str | None, list[str]]:
    """Extract the thread id from the exec's own `--json` stdout.

    Scanning the sessions dir is unsafe: an exec may reuse a thread id that
    already exists on disk (e.g. after resume), so the first matching jsonl
    could be an old file.  `thread.started` on stdout is authoritative.
    """
    import queue

    q: queue.Queue[bytes] = queue.Queue()
    diagnostics: list[str] = []

    def reader() -> None:
        if proc.stdout:
            for line in proc.stdout:
                q.put(line)

    threading.Thread(target=reader, daemon=True).start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            raw = q.get(timeout=0.5)
        except queue.Empty:
            if proc.poll() is not None:
                break
            continue
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            diagnostics.append(line.decode("utf-8", "replace")[:1000])
            continue
        if obj.get("type") == "thread.started" and obj.get("thread_id"):
            return str(obj["thread_id"]), diagnostics
        if obj.get("type") in {"error", "turn.failed"}:
            diagnostics.append(json.dumps(obj, ensure_ascii=False)[:1000])
    return None, diagnostics


def send_message(
    session_id: str,
    message: str,
    owner_user_id: str,
    cwd: str | None = None,
    dangerous: bool = True,
    model: str | None = None,
    api_key: str | None = None,
) -> dict:
    """Dispatch one headless turn via `codex exec resume <sid> "<msg>"`.

    Returns immediately; the exec runs in the background and Codex writes the
    rollout jsonl itself, so get_history picks the turn up automatically.
    """
    if not message or not message.strip():
        return {"success": False, "error": "empty message"}
    # A previous turn (e.g. the create prompt) may still be running; wait for
    # the exec process to exit so turns serialize on one process at a time.
    deadline = time.monotonic() + 60
    while running_pid(session_id):
        if time.monotonic() >= deadline:
            return {"success": False, "error": "headless codex session is busy running a previous turn (waited 60s)"}
        time.sleep(1)

    codex_home = _codex_home_for_owner(owner_user_id)
    cli = _codex_cli()
    cmd = [cli, "exec", "resume", "--skip-git-repo-check", session_id]
    if dangerous:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    if model:
        cmd += ["-m", model]
    cmd += ["--json", message.strip()]

    env = _exec_env(owner_user_id, cwd or "")
    if model:
        env["CODEX_MODEL"] = model
    if api_key:
        env["CODEX_API_KEY"] = api_key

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
        return {"success": False, "error": f"codex exec resume failed to start: {exc}"}

    register_running(
        session_id,
        proc.pid,
        {"name": meta.get("name") or session_id[:12], "cwd": workdir, "owner": owner_user_id, "dangerous": bool(dangerous)},
    )
    threading.Thread(target=_reap, args=(proc, session_id, True), daemon=True).start()
    return {"success": True, "headless": True, "accepted": True, "pid": proc.pid}


def _reap(proc: subprocess.Popen, session_id: str, drain_stdout: bool = True) -> None:
    try:
        # Create already has _wait_for_session_id's reader draining stdout.
        # Resume has no such reader, so its reaper must drain the pipe or a
        # verbose JSON stream can fill the buffer and deadlock the child.
        if drain_stdout and proc.stdout:
            for _chunk in iter(lambda: proc.stdout.read(65536), b""):
                pass
        proc.wait(timeout=_EXEC_TIMEOUT)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    finally:
        clear_running(session_id, proc.pid)


def interrupt(session_id: str) -> bool:
    """Interrupt the running headless turn, if any."""
    pid = running_pid(session_id)
    if not pid:
        return False
    try:
        os.kill(pid, signal.SIGINT)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
    # give the child a moment, then hard kill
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
    """Kill the running turn (if any). Rollout jsonl is kept for history."""
    pid = running_pid(session_id)
    if pid:
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
    clear_running(session_id)
    return True
