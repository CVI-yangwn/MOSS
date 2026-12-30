#!/usr/bin/env bash
# ttyd command wrapper. Arguments come from MOSS after authorization, but keep a
# strict allowlist here as defense in depth: either an independent login shell
# or one existing, exactly named tmux target. Never interpret arbitrary commands.
set -eu
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

# Attaching a browser terminal resizes the tmux window to the browser's pane
# size. Because tmux's `window-size` defaults to `latest`, detaching leaves the
# agent's pane at that small size, and the next capture-based status check
# (idle/waiting detection, prompts) can misread a reflowed TUI. Remember the
# window's original size and restore it when the remote client goes away.
_MOSS_RESTORE_SESS=""
_MOSS_RESTORE_WIN=""
_MOSS_RESTORE_SIZE=""
_MOSS_RESTORED=0

_moss_restore_window_size() {
    [ -n "$_MOSS_RESTORE_WIN" ] && [ -n "$_MOSS_RESTORE_SIZE" ] || return 0
    # Do not override size (or flip window-size back to manual) if another
    # client is still attached to this session/window.
    local sess_clients
    sess_clients="$(tmux list-clients -t "$_MOSS_RESTORE_SESS" 2>/dev/null | wc -l | tr -d ' ' || echo 0)"
    if [ "${sess_clients:-0}" -gt 0 ]; then
        return 0
    fi
    local w h
    w="${_MOSS_RESTORE_SIZE%x*}"
    h="${_MOSS_RESTORE_SIZE#*x}"
    case "$w" in ''|*[!0-9]*) return 0 ;; esac
    case "$h" in ''|*[!0-9]*) return 0 ;; esac
    tmux resize-window -t "$_MOSS_RESTORE_WIN" -x "$w" -y "$h" >/dev/null 2>&1 || true
}

_moss_on_exit() {
    if [ "$_MOSS_RESTORED" = 0 ]; then
        _MOSS_RESTORED=1
        _moss_restore_window_size
    fi
}

_moss_attach() {
    local sess="$1" info win_id size pty_rows pty_cols target_h
    info="$(tmux display-message -p -t "=$sess:" '#{window_id} #{window_width}x#{window_height}' 2>/dev/null || true)"
    win_id="${info%% *}"
    size="${info#* }"
    if [ -n "$win_id" ] && [ "$win_id" != "$info" ]; then
        _MOSS_RESTORE_SESS="=$sess"
        _MOSS_RESTORE_WIN="$win_id"
        _MOSS_RESTORE_SIZE="$size"
        trap _moss_on_exit EXIT
        trap 'exit 129' HUP
        trap 'exit 130' INT
        trap 'exit 143' TERM
        # Pre-resize the window to match ttyd's PTY before attaching so the TUI
        # redraws once at the target size instead of flashing old-size -> new-size.
        if read -r pty_rows pty_cols < <(stty size 2>/dev/null || true) && [ "${pty_rows:-0}" -gt 4 ] && [ "${pty_cols:-0}" -gt 20 ]; then
            target_h=$((pty_rows - 1))
            tmux resize-window -t "$win_id" -x "$pty_cols" -y "$target_h" >/dev/null 2>&1 || true
            sleep 0.05
        fi
        # Clear any `window-size manual` left by resize-window so tmux continues
        # to track browser resizes smoothly after attach.
        tmux set-window-option -t "$win_id" window-size latest >/dev/null 2>&1 || true
    fi
    # Eliminate tmux's default 500ms Esc delay so TUI dialogs respond to Esc immediately.
    tmux set-option -sg escape-time 10 >/dev/null 2>&1 || true
    tmux attach-session -t "=$sess"
}

mode="${1:-}"
case "$mode" in
    --shell)
        exec "${SHELL:-/bin/bash}" -l
        ;;
    --tmux)
        name="${2:-}"
        if [ -n "$name" ] && [[ "$name" =~ ^[A-Za-z0-9_.:-]{1,128}$ ]]; then
            if [[ "$name" == *:* ]]; then
                sess="${name%%:*}"
                win="${name#*:}"
                if [ -n "$sess" ] && [[ "$win" =~ ^[0-9]{1,6}(\.[0-9]{1,6})?$ ]] && tmux has-session -t "=$sess" 2>/dev/null; then
                    tmux select-window -t "=$sess:${win%%.*}" 2>/dev/null || true
                    if [[ "$win" == *.* ]]; then
                        tmux select-pane -t "=$sess:$win" 2>/dev/null || true
                    fi
                    _moss_attach "$sess"
                fi
            elif tmux has-session -t "=$name" 2>/dev/null; then
                _moss_attach "$name"
            fi
        fi
        printf 'Remote tmux target is unavailable.\r\n' >&2
        exit 1
        ;;
    --tmux-pane)
        pane="${2:-}"
        if [[ "$pane" =~ ^%[0-9]+$ ]] && [ "$(tmux display-message -p -t "$pane" '#{pane_id}' 2>/dev/null)" = "$pane" ]; then
            sess="$(tmux display-message -p -t "$pane" '#{session_name}' 2>/dev/null || true)"
            if [ -n "$sess" ]; then
                tmux select-window -t "$pane" 2>/dev/null || true
                tmux select-pane -t "$pane" 2>/dev/null || true
                _moss_attach "$sess"
            fi
        fi
        printf 'Remote tmux pane is unavailable.\r\n' >&2
        exit 1
        ;;
    --tmux-window)
        name="${2:-}"
        window="${3:-}"
        if [ -n "$name" ] && [[ "$name" =~ ^[A-Za-z0-9_.-]{1,128}$ ]] && [[ "$window" =~ ^[0-9]{1,6}$ ]] \
            && tmux has-session -t "=$name" 2>/dev/null \
            && tmux list-windows -t "=$name" -F '#{window_index}' 2>/dev/null | grep -Fxq "$window"; then
            tmux select-window -t "=$name:$window" 2>/dev/null || true
            _moss_attach "$name"
        fi
        printf 'Remote tmux window is unavailable.\r\n' >&2
        exit 1
        ;;
    *)
        printf 'Terminal mode is invalid.\r\n' >&2
        exit 2
        ;;
esac
