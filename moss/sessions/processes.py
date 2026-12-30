"""Process-tree, tty and tmux pane inspection for agent processes."""

import os
import re
import subprocess

from .ids import _validate_session_id


def _process_env_value(pid: int, key: str) -> str:
    """Read one environment value from a live process without exposing secrets."""
    if not pid or not key:
        return ""
    try:
        with open(f"/proc/{int(pid)}/environ", "rb") as f:
            entries = f.read().decode("utf-8", errors="replace").split("\0")
    except (OSError, ValueError):
        return ""
    prefix = key + "="
    return next((entry[len(prefix):] for entry in entries if entry.startswith(prefix)), "")


def is_pid_alive(pid: int) -> bool:
    return os.path.exists(f"/proc/{pid}")


def _collect_tmux_info() -> tuple[set[str], dict[str, str], dict[str, int]]:
    """Collect tmux pane info ONCE. Returns (tmux_ttys, tty_to_pane_target, cwd_to_claude_pid).

    Also builds a map of claude PIDs on tmux TTYs for fast lookup.
    """
    tmux_ttys: set[str] = set()
    tty_to_pane: dict[str, str] = {}
    try:
        result = subprocess.run(
            ["tmux", "list-panes", "-a", "-F",
             "#{pane_tty} #{session_name}:#{window_index}.#{pane_index}"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n"):
                parts = line.split(" ", 1)
                if len(parts) == 2:
                    tmux_ttys.add(parts[0])
                    tty_to_pane[parts[0]] = parts[1]
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass

    # Pre-collect all claude processes on tmux TTYs with their CWDs
    cwd_to_claude_pid: dict[str, int] = {}
    if tmux_ttys:
        for cpid, ps_tty in _find_claude_pids_on_ttys(tmux_ttys):
            try:
                proc_cwd = os.readlink(f"/proc/{cpid}/cwd")
                cwd_to_claude_pid[proc_cwd] = cpid
            except OSError:
                pass

    return tmux_ttys, tty_to_pane, cwd_to_claude_pid


def _is_claude_process(pid: int, comm: str) -> bool:
    """Check if a process is actually a claude process (handles node/claude.exe variants)."""
    if comm in ("claude", "claude.exe"):
        return True
    if comm == "node":
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read().decode("utf-8", errors="replace")
            return "claude" in cmdline
        except OSError:
            pass
    return False


def _claude_pid_has_session_jsonl(pid: int, sid: str) -> bool:
    """True when process ``pid`` currently has the rollout ``<sid>.jsonl`` open.

    Tells the live successor from a phantom predecessor after a Claude
    session-id rotation: both can be attributed the pane's live pid, but only
    the successor's rollout is actually held open by that process.
    """
    if not pid or not sid:
        return False
    try:
        fd_dir = f"/proc/{pid}/fd"
        for fd_name in os.listdir(fd_dir):
            try:
                target = os.readlink(os.path.join(fd_dir, fd_name))
            except OSError:
                continue
            if target.endswith(f"{sid}.jsonl"):
                return True
    except OSError:
        return False
    return False


def _tmux_pane_roots_by_tty() -> dict[str, list[int]] | None:
    """Return pane root PIDs keyed by TTY without scanning unrelated host processes."""
    try:
        panes = subprocess.run(
            ["tmux", "list-panes", "-a", "-F", "#{pane_tty}\t#{pane_pid}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    if getattr(panes, "returncode", 0) != 0:
        return None
    result: dict[str, list[int]] = {}
    for line in panes.stdout.splitlines():
        tty, separator, pid_text = line.partition("\t")
        if not separator or not tty or not pid_text.isdigit():
            continue
        pid = int(pid_text)
        normalized = tty.removeprefix("/dev/")
        result.setdefault(normalized, []).append(pid)
        result.setdefault(f"/dev/{normalized}", []).append(pid)
    return result


def _agent_type_from_process_tree(root_pid: int) -> str | None:
    """Detect a harness by reading only one tmux pane's bounded process tree."""
    saw_claude = False
    for pid in _process_tree_pids(root_pid):
        for agent_type in ("hermes", "agy", "codex", "claude"):
            if not _is_agent_process(pid, agent_type):
                continue
            if agent_type == "claude":
                saw_claude = True
                break
            return agent_type
    return "claude" if saw_claude else None


def _detect_agent_type_on_tty(tty_path: str) -> str | None:
    """Detect a harness on a pane TTY without an O(host process count) ``ps``."""
    if not tty_path:
        return None
    roots_by_tty = _tmux_pane_roots_by_tty()
    if roots_by_tty is None:
        return None
    for root_pid in roots_by_tty.get(tty_path, roots_by_tty.get(tty_path.removeprefix("/dev/"), [])):
        detected = _agent_type_from_process_tree(root_pid)
        if detected:
            return detected
    return None


def _agent_types_by_tty() -> dict[str, str] | None:
    """Detect agents by traversing tmux pane descendants, never all host processes."""
    roots_by_tty = _tmux_pane_roots_by_tty()
    if roots_by_tty is None:
        return None
    result: dict[str, str] = {}
    # The map contains normalized and /dev-prefixed aliases. Scan each pane once.
    for tty, roots in roots_by_tty.items():
        if tty.startswith("/dev/"):
            continue
        for root_pid in roots:
            detected = _agent_type_from_process_tree(root_pid)
            if detected:
                result[tty] = detected
                result[f"/dev/{tty}"] = detected
                break
    return result


def _proc_tty_nr(pid: int, _proc_root: str = "/proc") -> int:
    """Read controlling terminal device number (tty_nr) from /proc/<pid>/stat."""
    try:
        with open(f"{_proc_root}/{pid}/stat") as stat_file:
            return int(stat_file.read().rsplit(")", 1)[1].split()[4])
    except (OSError, IndexError, ValueError):
        return 0


def _process_tree_pids(root_pid: int, max_processes: int = 256, *, _proc_root: str = "/proc") -> list[int]:
    """Return a bounded breadth-first snapshot of a Linux process subtree.

    Stops at foreign PTY boundaries (e.g., JupyterLab / code-server web terminals
    that allocate a separate controlling pts/Y), while keeping same-TTY and
    headless/detached (tty_nr == 0) descendants.
    """
    if root_pid <= 0 or max_processes <= 0:
        return []
    root_tty = _proc_tty_nr(root_pid, _proc_root)
    result: list[int] = []
    queue = [root_pid]
    seen: set[int] = set()
    while queue and len(result) < max_processes:
        pid = queue.pop(0)
        if pid in seen:
            continue
        seen.add(pid)
        if root_tty > 0 and pid != root_pid:
            child_tty = _proc_tty_nr(pid, _proc_root)
            if child_tty > 0 and child_tty != root_tty:
                continue
        result.append(pid)
        try:
            with open(f"{_proc_root}/{pid}/task/{pid}/children") as child_file:
                children = [int(value) for value in child_file.read().split() if value.isdigit()]
        except OSError:
            children = []
        queue.extend(child_pid for child_pid in children if child_pid not in seen)
    return result


def _codex_resume_session_id_from_pid(root_pid: int) -> str | None:
    """Extract ``codex ... resume <uuid>`` from a pane process subtree."""
    if root_pid <= 0:
        return None
    try:
        pids_to_check = _process_tree_pids(root_pid)
    except (ValueError, OSError):
        return None
    for pid in pids_to_check:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as cmdline_file:
                raw = cmdline_file.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        if "codex" not in raw or "resume" not in raw:
            continue
        args = [part for part in raw.split("\0") if part]
        for index, arg in enumerate(args):
            if arg != "resume":
                continue
            if index + 1 < len(args) and _validate_session_id(args[index + 1]):
                return args[index + 1]
        text = raw.replace("\0", " ")
        match = re.search(
            r"\bresume\s+(['\"]?)([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\1\b",
            text,
        )
        if match:
            return match.group(2)
    return None


def is_hermes_process_cmdline(comm: str, args: str) -> bool:
    """Return True only for interactive Hermes CLI/TUI chat processes."""
    comm_l = (comm or "").strip().lower()
    args_l = (args or "").lower()
    combined = f" {comm_l} {args_l} "

    # Exclude background daemons, kernels, supervisors, and helper services.
    if any(marker in combined for marker in (
        "process_supervisor", "hermes_kernel_", "/cc/hub.py", "/cc/web.py", "lsp-ty",
    )):
        return False

    if "hermes-tui" in combined:
        return True

    looks_like_hermes = (
        comm_l in {"hermes", "hermes.exe"}
        or "from hermes_cli.main import main" in args_l
        or "-m hermes_cli.main" in args_l
        or "hermes_cli/main.py" in args_l
        or "/.hermes/bin/hermes" in args_l
        or "/bin/hermes " in combined
    )
    if not looks_like_hermes:
        return False

    # Extract trailing argv tokens AFTER the inline bootstrap `-c` source block
    # (the bootstrap code itself mentions `--print-runtime-command` and
    # `--run-module` as string literals, so CLI flags must only be inspected on
    # the real trailing argv tokens).
    tail = args_l
    if "sys.exit(main())" in tail:
        tail = tail.rsplit("sys.exit(main())", 1)[1]
    elif "hermes_cli.main" in tail:
        tail = tail.rsplit("hermes_cli.main", 1)[1]
    elif "/bin/hermes" in tail:
        tail = tail.rsplit("/bin/hermes", 1)[1]
    else:
        raw_tokens = tail.split()
        if raw_tokens and os.path.basename(raw_tokens[0]) in {"hermes", "hermes.exe"}:
            tail = " ".join(raw_tokens[1:])

    tokens = tail.split()
    non_interactive_flags = {
        "--print-runtime-command", "--run-module",
        "--oneshot", "-z", "--version", "-v", "--help", "-h",
    }
    # Note: `-v` is `--verbose` inside `hermes chat`, so only reject `--version` / `--help` / `--oneshot` / `-z` / internal launcher flags.
    non_interactive_flags.discard("-v")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in non_interactive_flags:
            return False
        if tok in ("-p", "--profile", "-m", "--model", "--provider", "--reasoning",
                   "-t", "--toolsets", "--resume", "-r", "--in", "-s", "--skills",
                   "--usage-file", "--cpu-profile", "--base-url", "--api-key",
                   "--source", "--max-turns", "--run-budget", "-q", "--query", "--query-file"):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        # First positional argument: allow 'chat' (or no subcommand at all).
        return tok == "chat"
    return True


def _is_agent_process(pid: int, agent_type: str) -> bool:
    """Identify a live harness process across native and Node CLIs."""
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as comm_file:
            comm = comm_file.read().strip().lower()
        with open(f"/proc/{pid}/cmdline", "rb") as cmdline_file:
            args = cmdline_file.read().decode("utf-8", errors="replace").replace("\0", " ").lower()
    except OSError:
        return False
    combined = f" {comm} {args} "
    if agent_type == "agy":
        return comm in {"agy", "agy.exe"}
    if agent_type == "codex":
        return (
            comm == "codex"
            or "/bin/codex" in combined
            or "@openai/codex" in combined
            or "codex-linux-" in combined
        )
    if agent_type == "claude":
        return comm in {"claude", "claude.exe"} or "/bin/claude" in combined
    if agent_type == "hermes":
        return is_hermes_process_cmdline(comm, args)
    return False


def tmux_has_live_agent_process(tmux_name: str, agent_type: str) -> bool:
    """Require an actual harness descendant, not only a persisted tmux marker."""
    try:
        panes = subprocess.run(
            ["tmux", "list-panes", "-t", tmux_name, "-F", "#{pane_pid}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    if panes.returncode != 0:
        return False
    for pid_text in panes.stdout.splitlines():
        if not pid_text.strip().isdigit():
            continue
        if any(_is_agent_process(pid, agent_type) for pid in _process_tree_pids(int(pid_text.strip()))):
            return True
    return False


def _codex_agent_pid_from_pane(pane_pid: int) -> int:
    """Resolve the live native ``codex`` binary PID inside a tmux pane subtree."""
    if pane_pid <= 0:
        return 0
    fallback = 0
    for pid in _process_tree_pids(pane_pid):
        try:
            with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as f:
                comm = f.read().strip().lower()
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                args = f.read().decode("utf-8", errors="replace").replace("\0", " ").lower()
        except OSError:
            continue
        if "codex-code-mode" in comm or "codex-code-mode" in args:
            continue
        if comm == "codex":
            return pid
        if not fallback and _is_agent_process(pid, "codex"):
            fallback = pid
    return fallback


def resolve_codex_pid_for_tmux(tmux_target: str | None) -> int:
    """Locate the live ``codex`` binary PID for a tmux session/window/pane target."""
    if not tmux_target:
        return 0
    try:
        panes = subprocess.run(
            ["tmux", "list-panes", "-t", tmux_target, "-F", "#{pane_pid}"],
            capture_output=True, text=True, timeout=3,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 0
    if panes.returncode != 0:
        return 0
    for raw in panes.stdout.splitlines():
        if raw.strip().isdigit():
            found = _codex_agent_pid_from_pane(int(raw.strip()))
            if found > 0:
                return found
    return 0


def _find_claude_pids_on_ttys(ttys: set[str]) -> list[tuple[int, str]]:
    """Find Claude descendants of selected tmux panes without a full-host ``ps``."""
    results: list[tuple[int, str]] = []
    roots_by_tty = _tmux_pane_roots_by_tty()
    if roots_by_tty is None:
        return results
    seen: set[int] = set()
    for tty in ttys:
        normalized = tty.removeprefix("/dev/")
        ps_tty = f"/dev/{normalized}"
        for root_pid in roots_by_tty.get(normalized, []):
            for pid in _process_tree_pids(root_pid):
                if pid in seen or not _is_agent_process(pid, "claude"):
                    continue
                seen.add(pid)
                results.append((pid, ps_tty))
    return results


def _find_claude_on_tmux(tmux_ttys: set[str], expected_cwd: str = "") -> int | None:
    """Find a claude process running on a tmux TTY, optionally matching CWD."""
    for cpid, _ in _find_claude_pids_on_ttys(tmux_ttys):
        if expected_cwd:
            try:
                proc_cwd = os.readlink(f"/proc/{cpid}/cwd")
                if proc_cwd != expected_cwd:
                    continue
            except OSError:
                continue
        return cpid
    return None


def _process_start_time(pid: int) -> float:
    """Return process start time as unix seconds, or 0 when unavailable."""
    try:
        with open("/proc/stat") as f:
            boot_time = 0
            for line in f:
                if line.startswith("btime "):
                    boot_time = int(line.split()[1])
                    break
        if not boot_time:
            return 0
        with open(f"/proc/{pid}/stat") as f:
            fields = f.read().split()
        start_ticks = int(fields[21])
        ticks_per_second = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        return boot_time + (start_ticks / ticks_per_second)
    except (OSError, ValueError, IndexError, KeyError):
        return 0


def _find_tmux_pane(tty_path: str) -> str | None:
    """Find the tmux pane target (e.g. 'session:0.1') for a given TTY."""
    try:
        result = subprocess.run(
            ["tmux", "list-panes", "-a", "-F",
             "#{pane_tty} #{session_name}:#{window_index}.#{pane_index}"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return None
        for line in result.stdout.strip().split("\n"):
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[0] == tty_path:
                return parts[1]
    except (subprocess.TimeoutExpired, FileNotFoundError):
        pass
    return None


def _pid_has_real_tty(pid: int) -> str | None:
    """Return the TTY path if PID has a real terminal, else None."""
    try:
        tty = os.readlink(f"/proc/{pid}/fd/0")
        if tty.startswith("/dev/pts/") or tty.startswith("/dev/tty"):
            return tty
    except OSError:
        pass
    return None


def _process_start_epoch(pid: int) -> float:
    """Unix time a process started at (0.0 when unreadable)."""
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            fields = f.read().rsplit(")", 1)[1].split()
        ticks = int(fields[19])  # field 22 overall: starttime in clock ticks since boot
        with open("/proc/stat") as f:
            boot = next(int(line.split()[1]) for line in f if line.startswith("btime"))
        return boot + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration):
        return 0.0
