"""Delivering prompts, slash commands and keys to agent terminals."""

import fcntl
import logging
import os
import subprocess
import time
import uuid as uuid_mod

from .processes import _find_tmux_pane, _pid_has_real_tty, is_pid_alive
from .claude_discovery import _find_session_tmux_pane, get_session_metadata
from .pane_state import _drop_waiting_cache


TMUX_SEND_KEYS_CHUNK = 512
TMUX_PASTE_THRESHOLD = 2048


TIOCSTI = 0x5412


def _tmux_send(pane: str, text: str, raw: bool) -> dict:
    """Send input via tmux send-keys. Works with ink-based interactive prompts."""
    log = logging.getLogger("moss.input")
    log.info("_tmux_send: pane=%s len=%d raw=%s", pane, len(text), raw)
    _drop_waiting_cache(pane)
    try:
        if raw:
            for ch in text:
                code = ord(ch)
                if 1 <= code <= 26:
                    # Ctrl+A..Z → "C-a".."C-z"
                    key_name = f"C-{chr(code + 96)}"
                    subprocess.run(["tmux", "send-keys", "-t", pane, key_name],
                                   timeout=5, check=True)
                elif ch in ("\r", "\n"):
                    subprocess.run(["tmux", "send-keys", "-t", pane, "Enter"],
                                   timeout=5, check=True)
                else:
                    subprocess.run(["tmux", "send-keys", "-t", pane, "-l", ch],
                                   timeout=5, check=True)
        else:
            return send_tmux_prompt(pane, text)
        return {"success": True, "message": f"Sent via tmux to {pane}", "method": "tmux"}
    except subprocess.CalledProcessError as e:
        return {"success": False, "error": f"tmux send-keys failed: {e}"}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "tmux send-keys timed out"}


def send_tmux_prompt(tmux_name: str, message: str, submit: bool = True) -> dict:
    """Deliver the exact UTF-8 prompt as bracketed paste, never replay uncertain input."""
    if not message or not message.strip():
        return {"success": False, "error": "Empty message"}
    buffer_name = f"moss-send-{uuid_mod.uuid4().hex}"
    stage = "prepare"
    try:
        # -p adds paste delimiters when the TUI enables bracketed paste;
        # -r preserves LF instead of tmux converting it to carriage return.
        subprocess.run(["tmux", "load-buffer", "-b", buffer_name, "-"],
                       input=message.encode("utf-8"), capture_output=True, timeout=10, check=True)
        subprocess.run(["tmux", "send-keys", "-t", tmux_name, "C-a", "C-k", "C-u"],
                       capture_output=True, timeout=5, check=True)
        stage = "paste"
        subprocess.run(["tmux", "paste-buffer", "-p", "-r", "-b", buffer_name, "-t", tmux_name, "-d"],
                       capture_output=True, timeout=10, check=True)
        if submit:
            stage = "submit"
            time.sleep(0.2)
            subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"],
                           capture_output=True, timeout=5, check=True)
        return {"success": True, "method": "tmux-paste-buffer", "chars": len(message)}
    except Exception as exc:
        # Never resend after paste or submit: the TUI might already have consumed
        # all or part of the prompt even when tmux reports an error/timeout.
        return {"success": False, "error": f"Prompt {stage} failed ({type(exc).__name__}); not retried",
                "deliveryUncertain": stage in {"paste", "submit"}}
    finally:
        try:
            subprocess.run(["tmux", "delete-buffer", "-b", buffer_name], capture_output=True, timeout=3)
        except Exception:
            pass


def send_tmux_slash_command(tmux_name: str, command: str) -> dict:
    """Submit a slash command with an argument into a pi-style TUI.

    A plain :func:`send_tmux_prompt` is not enough here. When a slash command
    takes an argument (``/model <provider>/<id>``), pi's editor opens an argument
    autocomplete list, and while that list is open Enter is consumed as "confirm
    the highlighted completion" rather than "submit the line". The command text
    was typed correctly and then simply sat in the editor, so the switch looked
    like it had silently done nothing.

    Escape closes the completion list and leaves the typed text intact (it maps
    to ``tui.select.cancel`` while the list is open, and to a no-op interrupt
    otherwise), so send Escape between the text and Enter. Verified against
    dell-pi 0.82.1 in a scratch TUI.
    """
    clean = " ".join((command or "").split())
    if not clean:
        return {"success": False, "error": "Empty command"}
    result = send_tmux_prompt(tmux_name, clean, submit=False)
    if not result.get("success"):
        return result
    try:
        # Let the async completion request land before dismissing it; otherwise
        # the list can open *after* the Escape and swallow the Enter anyway.
        time.sleep(0.6)
        subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Escape"],
                       capture_output=True, timeout=5, check=True)
        time.sleep(0.2)
        subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"],
                       capture_output=True, timeout=5, check=True)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc), "method": "tmux-slash-command"}
    return {**result, "method": "tmux-slash-command", "dismissedAutocomplete": True}


def send_terminal_input(session_id: str, text: str, raw: bool = False) -> dict:
    """Inject text into a running session's terminal.

    Tries tmux send-keys first (works with ink prompts), falls back to TIOCSTI.
    Uses session-id-based lookup to avoid sending to the wrong tmux pane.
    """
    log = logging.getLogger("moss.input")
    log.info("send_terminal_input: sid=%s text=%r raw=%s", session_id[:8], text, raw)

    meta = get_session_metadata(session_id)
    if not meta:
        return {"success": False, "error": "Session not found"}

    pid = meta.get("pid")
    if not pid:
        return {"success": False, "error": "No PID in session metadata"}

    if not is_pid_alive(pid):
        return {"success": False, "error": f"Process {pid} is not alive"}

    # Strategy 1: Session's own PID has a real TTY on tmux → use it directly
    tty_path = _pid_has_real_tty(pid)
    if tty_path:
        tmux_pane = _find_tmux_pane(tty_path)
        if tmux_pane:
            log.info("send_terminal_input: using Strategy 1 (pid tty), pane=%s", tmux_pane)
            return _tmux_send(tmux_pane, text, raw)

    # Strategy 2: PID not on tmux (bridge process, or TTY not in tmux)
    # → search session JSON files + safe CWD fallback
    tmux_pane, tmux_pid = _find_session_tmux_pane(session_id)
    if tmux_pane:
        log.info("send_terminal_input: using Strategy 2 (session lookup), pane=%s", tmux_pane)
        return _tmux_send(tmux_pane, text, raw)

    # Strategy 3: No tmux pane found — fall back to TIOCSTI if we have a TTY
    if not tty_path:
        return {"success": False, "error": f"Session {session_id[:8]} has no accessible terminal (PID {pid} has no TTY and no tmux pane found)"}

    try:
        fd = os.open(tty_path, os.O_RDWR)
        try:
            # Clear any residual input first (Ctrl+U = 0x15)
            fcntl.ioctl(fd, TIOCSTI, b"\x15")
            for ch in text:
                fcntl.ioctl(fd, TIOCSTI, ch.encode())
            if not raw:
                # Use \r (carriage return) not \n — ink prompts need \r to submit
                fcntl.ioctl(fd, TIOCSTI, b"\r")
        finally:
            os.close(fd)
    except PermissionError:
        return {"success": False, "error": f"Permission denied writing to {tty_path}"}
    except OSError as e:
        return {"success": False, "error": f"Failed to inject input: {e}"}

    return {"success": True, "message": f"Sent {len(text)} chars to {tty_path}", "pid": pid, "method": "tiocsti"}


_ALLOWED_TMUX_KEYS = frozenset({
    "Up", "Down", "Left", "Right", "Enter", "Space", "Escape", "Tab",
    "BSpace", "DC", "Home", "End", "PageUp", "PageDown",
})


def send_terminal_keys(session_id: str, keys: list[str], pane: str | None = None) -> dict:
    """Send a sequence of named tmux keys to the session's terminal pane."""
    log = logging.getLogger("moss.input")
    log.info("send_terminal_keys: sid=%s keys=%r", session_id[:8], keys)

    if not pane:
        pane, _ = _find_session_tmux_pane(session_id)
    if not pane:
        return {"success": False, "error": "No tmux pane found for session"}

    _drop_waiting_cache(pane)
    sent = 0
    try:
        for key in keys:
            if key not in _ALLOWED_TMUX_KEYS:
                return {"success": False, "error": f"Key not allowed: {key}"}
            subprocess.run(["tmux", "send-keys", "-t", pane, key],
                           capture_output=True, timeout=5, check=True)
            sent += 1
            time.sleep(0.05)
        return {"success": True, "message": f"Sent {sent} keys to {pane}", "method": "tmux_keys"}
    except subprocess.CalledProcessError as e:
        return {"success": False, "error": f"tmux send-keys failed at key {sent}: {e.stderr}"}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": f"tmux send-keys timed out at key {sent}"}
