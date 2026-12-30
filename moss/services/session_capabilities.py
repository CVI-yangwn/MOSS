"""Pure helpers describing what a session can do in its current drive mode.

Kept separate from :mod:`moss.services.harness_modes` so discovery modules
can compute ``modeCapabilities`` without creating an import cycle with
``attach_terminal``.
"""

from __future__ import annotations

_ATTACHABLE = {"claude", "codex"}


def drive_mode(meta: dict) -> str:
    if meta.get("headlessRpc") or (meta.get("raw") or {}).get("headlessRpc"):
        return "rpc"
    if meta.get("headless"):
        return "headless"
    if meta.get("tmuxSession") or meta.get("inTmux"):
        return "tmux"
    return "none"


def session_capabilities(meta: dict) -> dict:
    """Mode-dependent abilities of a live session (all False when offline)."""
    harness = str(meta.get("harness") or meta.get("kind") or "").lower()
    mode = drive_mode(meta) if meta.get("alive") else "none"
    tmux = mode == "tmux"
    structured = mode in {"headless", "rpc"}
    return {
        "mode": mode,
        "chat": mode != "none",
        "interrupt": mode != "none",
        # Messages sent mid-turn wait their turn instead of bouncing.
        "queue": tmux or (mode == "headless" and harness == "claude"),
        "remote": tmux,
        "keys": tmux,
        # Headless: next turn uses the new model. TUI: /model in the terminal.
        "modelSwitch": structured or (tmux and harness in {"claude", "codex"}),
        "attachTerminal": mode == "headless" and harness in _ATTACHABLE,
        "toHeadless": tmux and harness in {"claude", "codex"},
    }
