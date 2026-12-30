"""Host operations: owner-scoped tmux control and bounded command execution.

Exposes four primitives used by the ``/api/host/*`` routes and the
``moss_tmux_new`` / ``moss_tmux_send`` / ``moss_tmux_capture`` / ``moss_exec`` MCP
tools so an agent can drive the host directly:

  * :func:`host_tmux_new`     — create a tmux session owned by the caller
  * :func:`host_tmux_send`    — send a command/keys to a tmux session the caller owns
  * :func:`host_tmux_capture` — capture a pane's visible scrollback (secret-redacted)
  * :func:`host_exec`         — run a shell command with a timeout + output truncation

Security model (see the task brief's hard constraints):
  * Every primitive takes the authenticated :class:`CurrentUser`. The tmux
    primitives enforce ownership via :func:`ownership.owns_tmux` so one user
    cannot drive or read another user's panes; a freshly created session is
    recorded to the caller via :func:`ownership.set_tmux_owner`.
  * New tmux sessions and :func:`host_exec` run with a sanitized environment
    (:func:`_safe_subprocess_env`) that strips secret-bearing variables, so
    credentials/tokens never land in tmux scrollback or command output.
  * All captured/returned output is scrubbed by :func:`_redact_secrets` and
    truncated to :data:`MAX_OUTPUT_BYTES`.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Any

from ..auth import CurrentUser
from ..ownership import is_local_operator, owns_tmux, set_tmux_owner

# ── Limits ────────────────────────────────────────────────────────────────
MAX_OUTPUT_BYTES = 64 * 1024
DEFAULT_EXEC_TIMEOUT = 30.0
MAX_EXEC_TIMEOUT = 300.0
MAX_CAPTURE_LINES = 2000
DEFAULT_CAPTURE_LINES = 200


# ── Authorization gate ──────────────────────────────────────────────────────

def _host_ops_enabled() -> bool:
    """Host command/tmux exec is OFF by default; operator opts in explicitly."""
    return os.environ.get("MOSS_ENABLE_HOST_OPS", "").strip().lower() in {"1", "true", "yes", "on"}


def _host_ops_allowlist() -> set[str]:
    raw = os.environ.get("MOSS_HOST_OPS_ALLOWLIST", "")
    return {part.strip() for part in raw.split(",") if part.strip()}


def _host_ops_permitted(user: CurrentUser) -> bool:
    """Operator (single-tenant default identity) or an allowlisted owner."""
    if is_local_operator(user):
        return True
    allow = _host_ops_allowlist()
    return bool(getattr(user, "user_id", "") in allow or getattr(user, "username", "") in allow)


def _host_ops_gate(user: CurrentUser) -> dict[str, Any] | None:
    """Forbidden result when the caller may not use host ops, else None.

    Default-deny: the whole host-control surface is disabled unless
    MOSS_ENABLE_HOST_OPS is set, and even then only the operator or an
    allowlisted owner (MOSS_HOST_OPS_ALLOWLIST, comma-separated user ids or
    usernames) may use it. A normal write-scoped non-operator user always gets
    Forbidden -> 403. This GATE (not output redaction) is what protects on-disk
    secret files such as ~/.moss/mcp_tokens.json, which a shell could
    otherwise `cat` directly regardless of env sanitization.
    """
    if not _host_ops_enabled():
        return {"success": False, "error": "Forbidden",
                "reason": "host ops disabled; set MOSS_ENABLE_HOST_OPS=1 to enable"}
    if not _host_ops_permitted(user):
        return {"success": False, "error": "Forbidden",
                "reason": "host ops require operator or MOSS_HOST_OPS_ALLOWLIST membership"}
    return None

# tmux target names are passed on a command line; keep them strict to avoid
# any argument/option injection and to match tmux's own accepted charset.
_TMUX_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# Environment variables whose names look secret-bearing. Stripped before any
# host command/tmux session runs so a stray `env`/`printenv` can't dump them.
# The allow-set carries session-plumbing vars whose names brush the pattern
# (e.g. SSH_AUTH_SOCK matched the old bare "AUTH") but hold socket/display
# handles, not credentials — dropping them breaks ssh-agent/X/DBus for no gain.
_SECRET_NAME_ALLOW = {
    "SSH_AUTH_SOCK", "SSH_AGENT_PID", "XAUTHORITY",
    "DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS",
}
_SECRET_NAME_RE = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|_KEY|APIKEY|API_KEY|CREDENTIAL|_SK\b|^SK_|SESSION_KEY|AUTHORIZATION|AUTH_TOKEN)",
    re.IGNORECASE,
)

# Secret-looking value patterns redacted from any returned/captured output even
# when their source isn't a known env var (e.g. a key pasted into a command).
_SECRET_VALUE_RES = [
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{12,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"moss-mcp-[0-9a-f]{32,}"),
]

REDACTION = "***REDACTED***"


def _is_secret_env_name(name: str) -> bool:
    if (name or "").upper() in _SECRET_NAME_ALLOW:
        return False
    return bool(_SECRET_NAME_RE.search(name or ""))


def _collect_secret_values() -> list[str]:
    """Actual secret strings currently in the environment, longest first.

    Used to scrub any that leak into captured scrollback or command output.
    """
    values = {
        v for k, v in os.environ.items()
        if _is_secret_env_name(k) and v and len(v) >= 6
    }
    return sorted(values, key=len, reverse=True)


def _safe_subprocess_env() -> dict[str, str]:
    """A copy of the environment with secret-bearing variables removed."""
    env = {k: v for k, v in os.environ.items() if not _is_secret_env_name(k)}
    env.setdefault("PATH", os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"))
    env.setdefault("HOME", os.environ.get("HOME", "/root"))
    return env


def _redact_secrets(text: str) -> str:
    if not text:
        return text
    for secret in _collect_secret_values():
        if secret in text:
            text = text.replace(secret, REDACTION)
    for pat in _SECRET_VALUE_RES:
        text = pat.sub(REDACTION, text)
    return text


def _truncate(text: str) -> tuple[str, bool]:
    """Return (text, truncated) clamped to MAX_OUTPUT_BYTES (keeping the tail)."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= MAX_OUTPUT_BYTES:
        return text, False
    clipped = raw[-MAX_OUTPUT_BYTES:].decode("utf-8", errors="replace")
    return clipped, True


def _valid_name(name: str) -> bool:
    return bool(_TMUX_NAME_RE.match(name or ""))


def _tmux_has_session(name: str) -> bool:
    try:
        return subprocess.run(
            ["tmux", "has-session", "-t", f"={name}"],
            capture_output=True, timeout=5,
        ).returncode == 0
    except Exception:
        return False


# ── Primitives ──────────────────────────────────────────────────────────────

def host_tmux_new(
    user: CurrentUser,
    name: str,
    work_dir: str = "",
    command: str = "",
) -> dict[str, Any]:
    """Create a detached tmux session owned by ``user``.

    Env is sanitized so no secret-bearing variable is inherited into the pane.
    An optional ``command`` is typed into the new session after creation.
    """
    if (denied := _host_ops_gate(user)) is not None:
        return denied
    name = (name or "").strip()
    if not _valid_name(name):
        return {"success": False, "error": "name must match [A-Za-z0-9._-]{1,64}"}
    if _tmux_has_session(name):
        return {"success": False, "error": f"tmux session already exists: {name}"}
    work_dir = (work_dir or "").strip()
    if work_dir and not os.path.isdir(work_dir):
        return {"success": False, "error": f"work_dir not found: {work_dir}"}
    argv = ["tmux", "new-session", "-d", "-s", name]
    if work_dir:
        argv += ["-c", work_dir]
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=10,
            env=_safe_subprocess_env(),
        )
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "tmux new-session timed out"}
    except Exception as exc:  # pragma: no cover - defensive
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}
    if proc.returncode != 0:
        return {"success": False, "error": _redact_secrets((proc.stderr or "tmux new-session failed").strip())}
    set_tmux_owner(name, user)
    result: dict[str, Any] = {"success": True, "tmux": name, "workDir": work_dir or None}
    if command.strip():
        send = host_tmux_send(user, name, command, enter=True)
        result["commandSent"] = bool(send.get("success"))
        if not send.get("success"):
            result["commandError"] = send.get("error")
    return result


def host_tmux_send(
    user: CurrentUser,
    name: str,
    keys: str,
    enter: bool = True,
) -> dict[str, Any]:
    """Send ``keys`` (a literal string) to a tmux session the caller owns.

    When ``enter`` is true an Enter key is sent after the literal text so a
    typed command actually runs. The caller-provided text is sent verbatim;
    no server-held secret is injected.
    """
    if (denied := _host_ops_gate(user)) is not None:
        return denied
    name = (name or "").strip()
    if not _valid_name(name):
        return {"success": False, "error": "invalid tmux name"}
    if not _tmux_has_session(name):
        return {"success": False, "error": f"no such tmux session: {name}"}
    if not owns_tmux(name, user):
        return {"success": False, "error": "Forbidden"}
    if keys is None:
        keys = ""
    try:
        # Send the literal text first, then a separate Enter so the content is
        # never interpreted as tmux key names (which `-l` disables). The target
        # uses the bare name: tmux's `=` exact-match prefix is only accepted for
        # session targets (has-session), not pane targets (send-keys here).
        subprocess.run(
            ["tmux", "send-keys", "-t", name, "-l", keys],
            capture_output=True, text=True, timeout=10, check=True,
        )
        if enter:
            subprocess.run(
                ["tmux", "send-keys", "-t", name, "Enter"],
                capture_output=True, text=True, timeout=10, check=True,
            )
    except subprocess.CalledProcessError as exc:
        return {"success": False, "error": _redact_secrets((exc.stderr or str(exc)).strip())}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "tmux send-keys timed out"}
    return {"success": True, "tmux": name, "enter": bool(enter)}


def host_tmux_capture(
    user: CurrentUser,
    name: str,
    lines: int = DEFAULT_CAPTURE_LINES,
) -> dict[str, Any]:
    """Capture the visible pane scrollback of a tmux session the caller owns.

    Output is secret-redacted and truncated to :data:`MAX_OUTPUT_BYTES`.
    """
    if (denied := _host_ops_gate(user)) is not None:
        return denied
    name = (name or "").strip()
    if not _valid_name(name):
        return {"success": False, "error": "invalid tmux name"}
    if not _tmux_has_session(name):
        return {"success": False, "error": f"no such tmux session: {name}"}
    if not owns_tmux(name, user):
        return {"success": False, "error": "Forbidden"}
    try:
        lines = max(1, min(MAX_CAPTURE_LINES, int(lines)))
    except (TypeError, ValueError):
        lines = DEFAULT_CAPTURE_LINES
    try:
        proc = subprocess.run(
            ["tmux", "capture-pane", "-t", name, "-p", "-S", f"-{lines}"],
            capture_output=True, text=True, timeout=10,
        )
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "tmux capture-pane timed out"}
    if proc.returncode != 0:
        return {"success": False, "error": _redact_secrets((proc.stderr or "capture failed").strip())}
    output, truncated = _truncate(_redact_secrets(proc.stdout or ""))
    return {"success": True, "tmux": name, "output": output, "truncated": truncated, "lines": lines}


def host_exec(
    user: CurrentUser,
    command: str,
    work_dir: str = "",
    timeout: float = DEFAULT_EXEC_TIMEOUT,
) -> dict[str, Any]:
    """Run ``command`` via ``bash -c`` with a bounded timeout + output cap.

    Runs with a sanitized environment (no secret-bearing variables) and
    secret-redacts/truncates stdout+stderr before returning.
    """
    if (denied := _host_ops_gate(user)) is not None:
        return denied
    command = (command or "").strip()
    if not command:
        return {"success": False, "error": "command is required"}
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        timeout = DEFAULT_EXEC_TIMEOUT
    timeout = max(1.0, min(MAX_EXEC_TIMEOUT, timeout))
    work_dir = (work_dir or "").strip() or None
    if work_dir and not os.path.isdir(work_dir):
        return {"success": False, "error": f"work_dir not found: {work_dir}"}
    started = time.time()
    try:
        proc = subprocess.run(
            ["bash", "-c", command],
            capture_output=True, text=True, timeout=timeout,
            cwd=work_dir, env=_safe_subprocess_env(),
        )
    except subprocess.TimeoutExpired as exc:
        partial = ""
        if exc.stdout:
            partial = exc.stdout if isinstance(exc.stdout, str) else exc.stdout.decode("utf-8", "replace")
        out, truncated = _truncate(_redact_secrets(partial))
        return {
            "success": False, "error": f"timed out after {timeout:.0f}s",
            "timedOut": True, "stdout": out, "truncated": truncated,
            "durationMs": int((time.time() - started) * 1000),
        }
    except Exception as exc:  # pragma: no cover - defensive
        return {"success": False, "error": f"{type(exc).__name__}: {exc}"}
    stdout, out_trunc = _truncate(_redact_secrets(proc.stdout or ""))
    stderr, err_trunc = _truncate(_redact_secrets(proc.stderr or ""))
    return {
        "success": proc.returncode == 0,
        "exitCode": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": out_trunc or err_trunc,
        "durationMs": int((time.time() - started) * 1000),
    }
