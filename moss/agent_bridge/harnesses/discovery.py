"""Process-tree scanning and Pi/Grok transcript discovery for tmux panes."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path


def _tmux_environment(tmux_name: str) -> dict[str, str]:
    try:
        result = subprocess.run(
            ["tmux", "show-environment", "-t", tmux_name],
            capture_output=True, text=True, timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {}
    if result.returncode != 0:
        return {}
    env: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if not line or line.startswith("-") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key] = value
    return env


_PROC_CHILDREN_CACHE_TTL = float(os.environ.get("MOSS_PROC_CHILDREN_CACHE_TTL", "1.0"))
_PROC_CHILDREN_CACHE: tuple[float, dict[int, list[int]]] | None = None
_PROC_CHILDREN_LOCK = threading.Lock()


def _proc_children_map() -> dict[int, list[int]]:
    """ppid -> children built from one /proc scan.

    Discovery walks the process tree of every tmux pane, several times per
    session (fd scan, env scan, start-time scan). Doing that with ``pgrep -P``
    forks one process per visited pid: ~250 forks and ~4s per discovery pass on
    a box with 20 panes, which is what made the whole UI feel sluggish. A single
    /proc scan costs ~30ms and is shared through a short TTL cache.
    """
    global _PROC_CHILDREN_CACHE
    now = time.monotonic()
    with _PROC_CHILDREN_LOCK:
        cached = _PROC_CHILDREN_CACHE
        if cached and now - cached[0] < _PROC_CHILDREN_CACHE_TTL:
            return cached[1]

    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        entries = []
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", "rb") as handle:
                data = handle.read()
            # comm can contain spaces/parens; ppid is the 2nd field after ")".
            ppid = int(data.rsplit(b")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        children.setdefault(ppid, []).append(int(entry))

    with _PROC_CHILDREN_LOCK:
        _PROC_CHILDREN_CACHE = (now, children)
    return children


def _descendant_pids(root_pid: int) -> list[int]:
    children = _proc_children_map()
    pids = [root_pid]
    seen = {root_pid}
    idx = 0
    while idx < len(pids):
        for child in children.get(pids[idx], ()):
            if child not in seen:
                seen.add(child)
                pids.append(child)
        idx += 1
    return pids


def _pi_jsonl_candidates_from_fds(tmux_name: str) -> list[str]:
    try:
        panes = subprocess.run(
            ["tmux", "list-panes", "-t", tmux_name, "-F", "#{pane_pid}"],
            capture_output=True, text=True, timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []
    if panes.returncode != 0:
        return []
    candidates: list[str] = []
    for raw_pid in panes.stdout.splitlines():
        if not raw_pid.strip().isdigit():
            continue
        for pid in _descendant_pids(int(raw_pid.strip())):
            fd_dir = f"/proc/{pid}/fd"
            try:
                for fd_name in os.listdir(fd_dir):
                    try:
                        target = os.readlink(os.path.join(fd_dir, fd_name))
                    except OSError:
                        continue
                    # Accept any session layout (owner-isolated homes do not
                    # always keep the "/pi/sessions/" path shape). The caller
                    # filters for files that actually look like Pi rollouts.
                    if target.endswith(".jsonl"):
                        candidates.append(target)
            except OSError:
                continue
    return candidates


def _pi_process_environments(tmux_name: str) -> list[dict[str, str]]:
    """Read Pi-related process env from the live pane process tree.

    Direct ``dell-pi`` launches deliberately unset the tmux environment and
    only export ``DELL_PI_AGENT_DIR``/``PI_CODING_AGENT_DIR`` in the node
    process. Reading /proc keeps discovery tied to the live pane instead of
    guessing from global user state.
    """
    try:
        panes = subprocess.run(
            ["tmux", "list-panes", "-t", tmux_name, "-F", "#{pane_pid}"],
            capture_output=True, text=True, timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []
    if panes.returncode != 0:
        return []

    wanted_prefixes = ("PI_", "DELL_PI_", "MOSS_")
    wanted_keys = {"HOME"}
    environments: list[dict[str, str]] = []
    for raw_pid in panes.stdout.splitlines():
        if not raw_pid.strip().isdigit():
            continue
        for pid in _descendant_pids(int(raw_pid.strip())):
            try:
                raw = Path(f"/proc/{pid}/environ").read_bytes()
            except OSError:
                continue
            env: dict[str, str] = {}
            for part in raw.split(b"\0"):
                if not part or b"=" not in part:
                    continue
                key_b, value_b = part.split(b"=", 1)
                key = key_b.decode("utf-8", errors="replace")
                if key in wanted_keys or key.startswith(wanted_prefixes):
                    env[key] = value_b.decode("utf-8", errors="replace")
            if any(
                key in env
                for key in ("DELL_PI_AGENT_DIR", "PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR")
            ):
                environments.append(env)
    return environments


def _pi_encoded_cwd_dir(cwd: str) -> str:
    resolved = os.path.abspath(os.path.expanduser(cwd or os.getcwd()))
    safe_path = resolved.lstrip("/\\").replace("/", "-").replace("\\", "-").replace(":", "-")
    return f"--{safe_path}--"


def _pi_session_dirs_from_envs(cwd: str, envs: list[dict[str, str]]) -> list[str]:
    dirs: list[str] = []
    seen: set[str] = set()
    cwd_dir = _pi_encoded_cwd_dir(cwd)

    def add(path: str) -> None:
        path = os.path.expanduser(str(path or "").strip())
        if not path:
            return
        norm = os.path.realpath(path)
        if norm not in seen:
            seen.add(norm)
            dirs.append(path)

    def add_sessions_root(root: str) -> None:
        root = str(root or "").strip()
        if not root:
            return
        add(root)
        add(os.path.join(root, cwd_dir))

    for env in envs:
        add_sessions_root(env.get("PI_CODING_AGENT_SESSION_DIR") or "")
        add_sessions_root(env.get("PI_SESSION_DIR") or "")
        for key in ("DELL_PI_AGENT_DIR", "PI_CODING_AGENT_DIR", "PI_HOME"):
            agent_dir = env.get(key) or ""
            if agent_dir:
                add_sessions_root(os.path.join(agent_dir, "sessions"))
        if env.get("DELL_PI_ROOT") and env.get("DELL_PI_USER"):
            add_sessions_root(os.path.join(env["DELL_PI_ROOT"], env["DELL_PI_USER"], "agent", "sessions"))
    return dirs


def _looks_like_pi_session_jsonl(path: str, session_dir: str = "") -> bool:
    """True when a JSONL path looks like a Pi session rollout.

    Pi rollouts are either named ``<timestamp>_<uuid>.jsonl`` (observed on the
    isolated per-owner homes) or ``rollout-*.jsonl``. When the tmux environment
    exposes PI_CODING_AGENT_SESSION_DIR, files inside it also qualify, which
    keeps the FD scan layout-agnostic.
    """
    name = os.path.basename(str(path))
    if not name.endswith(".jsonl"):
        return False
    if session_dir:
        root = os.path.realpath(session_dir).rstrip("/") + os.sep
        if os.path.realpath(str(path)).startswith(root):
            return True
    if "rollout-" in name:
        return True
    return re.search(r"_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl$", name) is not None


def _process_started_at(pid: int) -> float | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat.rsplit(")", 1)[1].strip().split()
        start_ticks = int(fields[19])
        clock_ticks = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        boot_time = 0
        with open("/proc/stat", encoding="utf-8") as proc_stat:
            for line in proc_stat:
                if line.startswith("btime "):
                    boot_time = int(line.split()[1])
                    break
        return boot_time + (start_ticks / clock_ticks) if boot_time else None
    except (OSError, ValueError, IndexError, KeyError):
        return None


def _pid_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part]


def _is_pi_agent_cmdline(cmdline: list[str]) -> bool:
    if not cmdline:
        return False
    argv0 = os.path.basename(cmdline[0])
    if argv0 in {"pi", "dell-pi"}:
        return True
    joined = "\0".join(cmdline)
    if "packages/coding-agent/dist/cli.js" in joined or "packages/coding-agent/dist/rpc-entry.js" in joined:
        return True
    if "/scripts/dell-pi" in joined:
        return True
    return False


def _tmux_session_names() -> list[str]:
    try:
        result = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True, timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _pi_pane_start_strict(tmux_name: str) -> float | None:
    """Start time of the pane's live Pi *agent* process, or None.

    Unlike :func:`_pi_process_started_at` this never falls back to the pane
    shell. Rollout ownership must not be attributed to a pane whose agent has
    exited (a crashed pane keeps its bash alive for days and would otherwise
    claim every rollout created since).
    """
    try:
        panes = subprocess.run(
            ["tmux", "list-panes", "-t", tmux_name, "-F", "#{pane_pid}"],
            capture_output=True, text=True, timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if panes.returncode != 0:
        return None
    starts: list[float] = []
    for raw_pid in panes.stdout.splitlines():
        raw_pid = raw_pid.strip()
        if not raw_pid.isdigit():
            continue
        pane_pid = int(raw_pid)
        for pid in _descendant_pids(pane_pid):
            if pid == pane_pid or not _is_pi_agent_cmdline(_pid_cmdline(pid)):
                continue
            started = _process_started_at(pid)
            if started is not None:
                starts.append(started)
    return max(starts) if starts else None


_PI_PANE_STARTS_CACHE_TTL = float(os.environ.get("MOSS_PI_PANE_STARTS_CACHE_TTL", "2.0"))
_PI_PANE_STARTS_CACHE: dict[str, tuple[float, dict[str, float]]] = {}
_PI_PANE_STARTS_LOCK = threading.Lock()


def _pi_pane_starts_for_cwd(cwd: str) -> dict[str, float]:
    """``tmux name -> Pi agent start time`` for live Pi panes sharing ``cwd``.

    Rollout-to-pane association needs the whole same-cwd cohort, not just this
    pane: only panes that can write into the same session dir compete for its
    rollouts, so the scan stays narrow. Resolving a session list walks many
    sessions in a row, so the cohort is cached for a couple of seconds.
    """
    target = os.path.realpath(cwd) if cwd else ""
    if not target:
        return {}
    now = time.time()
    with _PI_PANE_STARTS_LOCK:
        cached = _PI_PANE_STARTS_CACHE.get(target)
        if cached and (now - cached[0]) < _PI_PANE_STARTS_CACHE_TTL:
            return dict(cached[1])
    starts: dict[str, float] = {}
    for name in _tmux_session_names():
        try:
            panes = subprocess.run(
                ["tmux", "list-panes", "-t", name, "-F", "#{pane_current_path}"],
                capture_output=True, text=True, timeout=3,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            continue
        if panes.returncode != 0:
            continue
        paths = [line.strip() for line in panes.stdout.splitlines() if line.strip()]
        if not any(os.path.realpath(p) == target for p in paths):
            continue
        started = _pi_pane_start_strict(name)
        if started is not None:
            starts[name] = started
    with _PI_PANE_STARTS_LOCK:
        _PI_PANE_STARTS_CACHE[target] = (now, dict(starts))
        if len(_PI_PANE_STARTS_CACHE) > 128:
            _PI_PANE_STARTS_CACHE.clear()
    return starts


def _pi_process_started_at(tmux_name: str) -> float | None:
    try:
        panes = subprocess.run(
            ["tmux", "list-panes", "-t", tmux_name, "-F", "#{pane_pid}"],
            capture_output=True, text=True, timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None
    if panes.returncode != 0:
        return None
    starts: list[float] = []
    agent_starts: list[float] = []
    for raw_pid in panes.stdout.splitlines():
        raw_pid = raw_pid.strip()
        if not raw_pid.isdigit():
            continue
        pane_pid = int(raw_pid)
        for pid in _descendant_pids(pane_pid):
            started = _process_started_at(pid)
            if started is not None:
                starts.append(started)
                if pid != pane_pid and _is_pi_agent_cmdline(_pid_cmdline(pid)):
                    agent_starts.append(started)
    if agent_starts:
        return max(agent_starts)
    # Fallback for unusual launchers: the newest descendant is usually the
    # harness process; the pane shell can be much older when a tmux window is
    # reused.
    return max(starts) if starts else None


def _pi_session_metadata(path: str) -> tuple[str, float | None]:
    try:
        with open(path, encoding="utf-8") as f:
            first = json.loads(f.readline() or "{}")
        raw_timestamp = str(first.get("timestamp") or "")
        created = datetime.fromisoformat(raw_timestamp.replace("Z", "+00:00")).timestamp() if raw_timestamp else None
        return str(first.get("cwd") or ""), created
    except (OSError, json.JSONDecodeError, ValueError):
        return "", None


def _pi_session_parent(path: str) -> str | None:
    """Return the ``parentSession`` recorded in a Pi rollout header, if any.

    Pi writes ``parentSession`` into the first line when a session is forked
    (both native pi ``--fork`` and cross-harness conversions). Matching it
    against the tmux env ``MOSS_FORKED_FROM`` gives an exact fork association
    that neither the FD scan nor start-time heuristics can provide.
    """
    try:
        with open(path, encoding="utf-8") as f:
            first = json.loads(f.readline() or "{}")
        return str(first.get("parentSession") or "") or None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


_PI_MESSAGE_COUNT_CACHE: dict[str, tuple[float, int, int]] = {}
_PI_MESSAGE_COUNT_LOCK = threading.Lock()
_PI_MESSAGE_COUNT_CACHE_MAX = 512


def _pi_jsonl_message_count(path: str) -> int:
    """Count user/assistant/tool-result messages in a Pi rollout JSONL.

    Cached on (mtime, size): candidate ranking calls this for every rollout in
    a session dir on every discovery pass, and re-parsing multi-MB transcripts
    each time dominated discovery cost.
    """
    try:
        stat = os.stat(path)
    except OSError:
        return 0
    with _PI_MESSAGE_COUNT_LOCK:
        cached = _PI_MESSAGE_COUNT_CACHE.get(path)
        if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
            return cached[2]

    count = 0
    try:
        with open(path, encoding="utf-8") as f:
            for raw_line in f:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    item = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if item.get("type") != "message":
                    continue
                msg = item.get("message")
                if not isinstance(msg, dict):
                    continue
                role = str(msg.get("role") or "")
                if role in {"user", "assistant", "toolResult"}:
                    count += 1
    except OSError:
        return 0

    with _PI_MESSAGE_COUNT_LOCK:
        if len(_PI_MESSAGE_COUNT_CACHE) >= _PI_MESSAGE_COUNT_CACHE_MAX:
            _PI_MESSAGE_COUNT_CACHE.clear()
        _PI_MESSAGE_COUNT_CACHE[path] = (stat.st_mtime, stat.st_size, count)
    return count


def _latest_pi_jsonl_for_tmux(tmux_name: str, cwd: str) -> str | None:
    """Pick the JSONL that belongs to the live tmux pane.

    Forked Pi agents inherit the parent process' open file descriptors, so the
    FD set can contain several JSONL files (old session plus the new rollout).
    Ranking is therefore layered:
      1. FD-open candidates whose created timestamp matches the pane's newest
         process start (strict match; only the newly created rollout qualifies
         in a fork);
      2. FD-open candidates that are being written right now (resume case,
         where created is old but mtime is fresh);
      3. remaining FD evidence, then glob candidates scored by cwd/start/fresh.
    """
    tmux_env = _tmux_environment(tmux_name)
    process_envs = _pi_process_environments(tmux_name)
    env = {}
    for process_env in process_envs:
        env.update(process_env)
    env.update(tmux_env)
    session_dirs = _pi_session_dirs_from_envs(cwd, [tmux_env, *process_envs])

    # Newer Pi exports the exact active rollout path. Prefer it over all
    # heuristics: long-running sessions may spawn fresh child processes, and
    # same-cwd scratch rollouts can otherwise shadow the real conversation.
    for source_env in [*process_envs, tmux_env]:
        session_file = (source_env.get("PI_SESSION_FILE") or "").strip()
        if not session_file or not os.path.isfile(session_file):
            continue
        if not (
            _looks_like_pi_session_jsonl(session_file)
            or any(_looks_like_pi_session_jsonl(session_file, session_dir) for session_dir in session_dirs)
        ):
            continue
        session_cwd, _created = _pi_session_metadata(session_file)
        if session_cwd and os.path.realpath(session_cwd) == os.path.realpath(cwd):
            return session_file

    fd_candidates = {
        path for path in _pi_jsonl_candidates_from_fds(tmux_name)
        if _looks_like_pi_session_jsonl(path)
        or any(_looks_like_pi_session_jsonl(path, session_dir) for session_dir in session_dirs)
    }
    candidates: set[str] = set(fd_candidates)
    for session_dir in session_dirs:
        if session_dir and os.path.isdir(session_dir):
            candidates.update(str(path) for path in Path(session_dir).glob("*.jsonl"))
    # A fork records its source jsonl in MOSS_FORKED_FROM. That source rollout
    # must never be picked as the live session: it was created before the
    # pane's process (so it wins the start-match window) while the forked
    # rollout, created a few seconds later in the same process, is the one
    # actually being written.
    forked_from = (env.get("MOSS_FORKED_FROM") or "").strip()
    if forked_from:
        candidates = {
            path for path in candidates
            if os.path.realpath(path) != os.path.realpath(forked_from)
        }
        # Exact fork association: Pi records the source rollout in the first
        # line of the child rollout. When the tmux env names the same source,
        # the child jsonl is unambiguous even while the child process still
        # holds inherited FDs to older rollouts.
        #
        # But the child recorded here may be a stale *seed* copy: forking
        # writes the initial child rollout into the MOSS per-owner home, then
        # the live agent restarts and appends its real transcript elsewhere
        # (e.g. the dell-pi home keyed by the pane's own PI_CODING_AGENT_DIR),
        # leaving a fresh rollout with no parent header. That orphaned seed
        # froze before the live agent even started, so trusting it pins the UI
        # to a truncated fork snapshot. Only honour a fork child that was still
        # being written at/after the pane's live agent start; otherwise fall
        # through to scoring, which finds the actually-live rollout.
        strict_start = _pi_pane_start_strict(tmux_name)
        exact_children = [
            path for path in candidates
            if _pi_session_parent(path) == forked_from
        ]
        if strict_start is not None:
            # Several siblings can fork the same parent within seconds. Mtime
            # alone then makes every pane select the newest sibling rollout.
            # Bind the child whose *creation* is closest to this pane's agent
            # start, within Pi's normal startup window; only use mtime as the
            # final tie-breaker.
            started_children = []
            for path in exact_children:
                _cwd, created = _pi_session_metadata(path)
                if created is None:
                    continue
                delta = created - strict_start
                if -2 <= delta <= 15:
                    started_children.append((abs(delta), -created, path))
            if started_children:
                return min(started_children)[2]
            fresh_children = [
                path for path in exact_children
                if (os.path.getmtime(path) if os.path.exists(path) else 0) >= strict_start - 5
            ]
            exact_children = fresh_children
        if exact_children:
            return max(exact_children, key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0)
    if not candidates:
        return None
    # Resumed Pi sessions keep their original JSONL, whose created timestamp is
    # old and whose mtime may trail other same-cwd rollouts. The tmux
    # environment persists the resumed session id, so a filename match is the
    # most precise association available.
    hint_sid = (env.get("MOSS_RESUME_SESSION_ID") or "").strip()
    if hint_sid:
        exact = [
            path for path in candidates
            if path.endswith(f"_{hint_sid}.jsonl") or path.endswith(f"{hint_sid}.jsonl")
        ]
        if exact:
            return max(exact, key=lambda path: os.path.getmtime(path) if os.path.exists(path) else 0)
    process_started = _pi_process_started_at(tmux_name)
    now = time.time()

    scored: list[tuple] = []
    for path in candidates:
        session_cwd, created = _pi_session_metadata(path)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0.0
        cwd_match = bool(session_cwd) and os.path.realpath(session_cwd) == os.path.realpath(cwd)
        fd_open = path in fd_candidates
        delta = (created - process_started) if (created is not None and process_started is not None) else None
        scored.append({
            "path": path,
            "cwd_match": cwd_match,
            "fd_open": fd_open,
            "created": created,
            "mtime": mtime,
            "delta": delta,
            "start_matched": delta is not None and -2 <= delta <= 15,
            "fresh": (now - mtime) <= 300,
            "message_count": _pi_jsonl_message_count(path),
        })

    def best(items: list[dict]) -> str | None:
        if not items:
            return None
        return max(items, key=lambda s: (s["mtime"], s["path"]))["path"]

    fd_items = [s for s in scored if s["fd_open"]]
    for select in (
        lambda: [s for s in fd_items if s["start_matched"] and s["cwd_match"]],
        lambda: [s for s in fd_items if s["start_matched"]],
        lambda: [s for s in fd_items if s["fresh"] and s["cwd_match"]],
        lambda: [s for s in fd_items if s["fresh"]],
        lambda: [s for s in fd_items if s["cwd_match"]],
        lambda: fd_items,
    ):
        picked = best(select())
        if picked:
            return picked

    glob_items = [s for s in scored if not s["fd_open"]]
    # Pi does not hold its rollout open (append-then-close), so `fd_items` is
    # always empty for it and everything below is a guess from file metadata.
    #
    # Ownership rule: a rollout belongs to the newest Pi pane that had already
    # started when the rollout was created. `/new` creates a fresh rollout
    # minutes or hours into a pane's life, so keying on "created within seconds
    # of MY process start" pinned history to the pre-`/new` conversation
    # forever. Asking "was any newer pane alive when this was created?" instead
    # handles `/new` and multiple same-cwd panes with one rule: a peer that
    # started later claims the rollouts created after it.
    if process_started is not None:
        # Only a pane with a LIVE agent can own a rollout. Attribute each rollout
        # to the newest agent that was already running when it was created, then
        # drop the ones a peer owns and take the most recently written of the
        # rest. This covers three cases with one rule:
        #   * `/new`: a rollout created mid-life belongs to this pane, so the
        #     newer transcript wins (keying on "created at my start" pinned
        #     history to the pre-`/new` conversation forever);
        #   * resume: a rollout created before this agent started is unclaimed by
        #     any peer, and its live mtime identifies it;
        #   * several same-cwd panes: a peer that started later claims the
        #     rollouts created after it, so transcripts cannot leak sideways.
        cohort = _pi_pane_starts_for_cwd(cwd)
        # A same-cwd pane only competes for these rollouts if it can actually
        # write into the same session dir. A stray `pi` sharing the cwd but
        # running under a different agent home (e.g. HOME=/root with no
        # DELL_PI_AGENT_DIR) writes its rollouts elsewhere; counting it as an
        # idle "authored nothing" peer wrongly blocked this pane from claiming
        # its own resumed rollout, pinning history to a stale scratch file.
        ref_dirs = {os.path.realpath(d) for d in session_dirs if d and os.path.isdir(d)}
        if ref_dirs and len(cohort) > 1:
            def _peer_shares_session_dir(peer_name: str) -> bool:
                if peer_name == tmux_name:
                    return True
                peer_tmux_env = _tmux_environment(peer_name)
                peer_process_envs = _pi_process_environments(peer_name)
                peer_dirs = _pi_session_dirs_from_envs(cwd, [peer_tmux_env, *peer_process_envs])
                peer_real = {os.path.realpath(d) for d in peer_dirs if d and os.path.isdir(d)}
                return bool(peer_real & ref_dirs)

            cohort = {
                name: start for name, start in cohort.items()
                if _peer_shares_session_dir(name)
            }
        own_start = cohort.get(tmux_name)
        if own_start is not None:
            def author_of(s: dict) -> float | None:
                """Newest cohort agent already running when the rollout appeared.

                ``None`` means the rollout predates every live pane, so it can
                only have been picked up by a resume.
                """
                created = s["created"]
                if created is None:
                    return None
                alive = [start for start in cohort.values() if start <= created + 2]
                return max(alive) if alive else None

            live = [
                s for s in glob_items
                if s["cwd_match"] and s["message_count"] > 0
            ]
            # Which cohort panes created something of their own? A pane that
            # created nothing must have resumed a pre-existing rollout, so it
            # gets first claim on the unauthored files. Without this contention
            # step a pane holding its own rollout would also match the resumed
            # one and, being newer on disk, steal it (two panes sharing a cwd
            # then render identical history).
            authored_by: dict[str, bool] = {name: False for name in cohort}
            for s in live:
                author = author_of(s)
                if author is None:
                    continue
                for name, start in cohort.items():
                    if start == author:
                        authored_by[name] = True
                        break
            idle_panes = {name for name, made in authored_by.items() if not made}
            # A killed peer disappears from ``cohort`` but its rollout remains
            # on disk. If every surviving pane authored something then
            # ``idle_panes`` is empty; treating that as permission for EVERY
            # pane to claim an unauthored/resumed file lets the killed peer's
            # freshly-flushed transcript jump into whichever live pane shares
            # the cwd (2026-09-28: data-cortex-worker-pi leaked into
            # data-cortex-dev-pi immediately after kill).
            #
            # A pane with a non-trivial authored rollout already has positive
            # ownership evidence and must keep it. Only an actually idle pane,
            # or one whose authored files are tiny abandoned scratch rollouts,
            # may fall back to a pre-existing unauthored/resumed transcript.
            own_authored = [s for s in live if author_of(s) == own_start]
            has_meaningful_authored = any(s["message_count"] > 4 for s in own_authored)
            own_max = max((s["message_count"] for s in own_authored), default=0)
            unauthored_max = max(
                (s["message_count"] for s in live if author_of(s) is None),
                default=0,
            )
            # Preserve the legitimate "tiny scratch + large resumed history"
            # case: the resumed transcript is overwhelmingly stronger evidence
            # than the pane's abandoned startup rollout. A killed peer's normal
            # transcript is typically comparable in size to the survivor's and
            # must not satisfy this escape hatch.
            strong_resume_evidence = unauthored_max > max(100, own_max * 3)
            may_take_resumed = (
                tmux_name in idle_panes
                or (not idle_panes and (not has_meaningful_authored or strong_resume_evidence))
            )

            candidates = []
            for s in live:
                if s["mtime"] < own_start - 5:
                    continue
                author = author_of(s)
                if author == own_start or (author is None and may_take_resumed):
                    candidates.append(s)
            picked = best(candidates)
            if picked:
                return picked

    # Exact start match wins over freshness when the transcript is non-trivial.
    # Two live panes can share one session dir and cwd (e.g. a headless RPC
    # session plus a TUI session in the same repo); the newest-mtime rule below
    # then resolves BOTH to whichever rollout was written last, leaking one
    # session's conversation into the other's history. A rollout created within
    # seconds of this pane's own process start belongs to this pane.
    # The message-count floor keeps an abandoned scratch rollout (created at
    # pane start, ~no messages) from shadowing a real resumed conversation.
    picked = best([
        s for s in glob_items
        if s["start_matched"] and s["cwd_match"] and s["message_count"] > 4
    ])
    if picked:
        return picked

    # A long-running/resumed Pi session may lose PI_SESSION_FILE and fd
    # evidence after reconnects, while its rollout was created long before the
    # current process. If the file was written after the live Pi process
    # started, that is stronger evidence than filename/created-time proximity.
    picked = best([
        s for s in glob_items
        if s["cwd_match"]
        and s["message_count"] > 0
        and process_started is not None
        and s["mtime"] >= process_started - 5
    ])
    if picked:
        return picked

    # If the active Pi process no longer exposes PI_SESSION_FILE, a same-cwd
    # scratch rollout created near the pane start can shadow the real resumed
    # conversation. Prefer a recently written non-trivial transcript before
    # falling back to process-start guesses.
    picked = best([s for s in glob_items if s["cwd_match"] and s["fresh"] and s["message_count"] > 4])
    if picked:
        return picked

    for select in (
        lambda: [s for s in glob_items if s["start_matched"] and s["cwd_match"]],
        lambda: [s for s in glob_items if s["start_matched"]],
    ):
        picked = best(select())
        if picked:
            return picked

    def score(s: dict) -> tuple:
        plausible = s["delta"] is not None and -2 <= s["delta"] <= 120
        delta_rank = -abs(s["delta"]) if s["delta"] is not None else float("-inf")
        # "plausible" (created close to the pane's process start, i.e. the
        # rollout belongs to THIS process) outranks "fresh": a long-running
        # original session can have its rollout created up to ~2 minutes after
        # the harness process starts, while a failed fork leaves a newer
        # orphan rollout (created days later) whose mtime is deceptively
        # fresh. Preferring plausible keeps the live session's own jsonl from
        # being shadowed by orphaned fork copies. Resumed sessions are already
        # pinned by MOSS_RESUME_SESSION_ID before scoring runs.
        return (s["cwd_match"], int(s["start_matched"]), int(plausible), int(s["fresh"]), delta_rank, s["mtime"])

    # Dead-pane fail-safe: if we reach the freshness glob with no fd evidence,
    # no resume hint and no live process in the pane, the glob is only a
    # cwd/freshness guess. With several sessions sharing one session dir it can
    # silently resolve ANOTHER session's rollout (a cross-session conversation
    # leak in history/sidebar). Fail safe and report nothing instead.
    if not fd_items and not hint_sid and not forked_from and process_started is None:
        return None

    return max(glob_items, key=score)["path"] if glob_items else None


def _latest_model_from_jsonl(path: str, harness: str) -> str | None:
    """Extract the most recent model marker without loading a whole transcript."""
    try:
        size = os.path.getsize(path)
        tail_bytes = min(size, 2 * 1024 * 1024)
        with open(path, "rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
                f.readline()
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None

    model = None
    for raw in lines:
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if harness == "pi":
            if item.get("type") == "model_change" and item.get("modelId"):
                model = str(item["modelId"]).strip()
            message = item.get("message")
            if isinstance(message, dict) and message.get("model"):
                model = str(message["model"]).strip()
        elif harness == "grok":
            if item.get("type") == "turn_started" and item.get("model_id"):
                model = str(item["model_id"]).strip()
            payload = item.get("payload")
            if isinstance(payload, dict) and payload.get("model_id"):
                model = str(payload["model_id"]).strip()
    return model or None


def _latest_pi_model_for_tmux(tmux_name: str, cwd: str) -> str | None:
    path = _latest_pi_jsonl_for_tmux(tmux_name, cwd)
    return _latest_model_from_jsonl(path, "pi") if path else None


def _latest_grok_model_for_tmux(tmux_name: str, cwd: str) -> str | None:
    """Find Grok's active event log through the process' open files."""
    candidates: set[str] = set()
    try:
        panes = subprocess.run(
            ["tmux", "list-panes", "-t", tmux_name, "-F", "#{pane_pid}"],
            capture_output=True, text=True, timeout=3,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        panes = None
    if panes and panes.returncode == 0:
        for raw_pid in panes.stdout.splitlines():
            if raw_pid.strip().isdigit():
                for pid in _descendant_pids(int(raw_pid.strip())):
                    try:
                        for fd_name in os.listdir(f"/proc/{pid}/fd"):
                            target = os.readlink(f"/proc/{pid}/fd/{fd_name}")
                            if target.endswith("events.jsonl"):
                                candidates.add(target)
                    except OSError:
                        continue

    env = _tmux_environment(tmux_name)
    for key in ("GROK_SESSION_DIR", "MOSS_GROK_SESSION_DIR"):
        root = env.get(key)
        if root and os.path.isdir(root):
            candidates.update(str(p) for p in Path(root).glob("**/events.jsonl"))
    if not candidates:
        return None
    ranked = sorted(candidates, key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    for path in ranked:
        model = _latest_model_from_jsonl(path, "grok")
        if model:
            return model
    return None
