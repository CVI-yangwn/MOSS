#!/bin/bash
# MOSS Watchdog — monitors and restarts services that die
# Usage: nohup bash scripts/watchdog.sh > /tmp/watchdog.log 2>&1 &
# To stop: kill $(cat /tmp/moss_watchdog.pid)
#
# Reads start commands from /tmp/moss_services.conf each loop.
# To update service params: edit that file — watchdog picks up changes live.

INTERVAL=30
MOSS_HOME="${MOSS_HOME:-$HOME/.moss}"
PORT="${MOSS_PORT:-8602}"
mkdir -p "$MOSS_HOME" 2>/dev/null || true
CONF="${MOSS_WATCHDOG_CONF:-$MOSS_HOME/moss_services.conf}"
PIDFILE="${MOSS_WATCHDOG_PIDFILE:-$MOSS_HOME/moss_watchdog_${PORT}.pid}"
PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

# Single instance only: a second watchdog doubles every restart attempt and
# both can race to launch the same service on the same port.
if [ -s "$PIDFILE" ]; then
    existing="$(cat "$PIDFILE" 2>/dev/null)"
    if [ -n "$existing" ] && [ "$existing" != "$$" ] && kill -0 "$existing" 2>/dev/null; then
        echo "[watchdog] Already running (PID $existing); exiting"
        exit 0
    fi
fi

echo $$ > "$PIDFILE"
echo "[watchdog] Started (PID $$), checking every ${INTERVAL}s"

# Write initial config if missing
write_default_conf() {
    local proj_dir app_python
    proj_dir="$(cd "$(dirname "$0")/.." && pwd)"
    app_python="${APP_PYTHON:-}"
    if [ -f "$MOSS_HOME/app_python.sh" ]; then
        # shellcheck disable=SC1090
        source "$MOSS_HOME/app_python.sh"
        app_python="${APP_PYTHON:-$app_python}"
    fi
    if [ -z "$app_python" ] || [ ! -x "$app_python" ]; then
        if [ -x "$MOSS_HOME/venv/bin/python" ]; then
            app_python="$MOSS_HOME/venv/bin/python"
        else
            app_python="$(command -v python3 2>/dev/null || echo /usr/bin/python3)"
        fi
    fi
    local log_dir="/tmp"
    if ! [ -w "/tmp" ] || [ "$(df -Pk /tmp 2>/dev/null | awk 'NR==2 {print $4}')" -lt 51200 ] 2>/dev/null; then
        log_dir="$MOSS_HOME/logs"
        mkdir -p "$log_dir" 2>/dev/null || true
    fi
    cat > "$CONF" <<CONF_EOF
# MOSS services config — watchdog reads this every loop
# Format: SERVICE_<PORT>="start command"
# Edit this file to change how services are restarted (no watchdog restart needed)

CC_DIR="$proj_dir"
# Source persisted Python from bootstrap discovery
[ -f "$MOSS_HOME/app_python.sh" ] && source "$MOSS_HOME/app_python.sh"
APP_PYTHON="$app_python"
MOSS_HOME="${MOSS_HOME}"
MOSS_TOOL_HOME="${MOSS_TOOL_HOME:-\$MOSS_HOME/tools}"

SERVICE_${PORT}="cd \$CC_DIR && MOSS_HOME=\$MOSS_HOME MOSS_TOOL_HOME=\$MOSS_TOOL_HOME nohup \$APP_PYTHON -m uvicorn moss.app:app --host 0.0.0.0 --port ${PORT} >> ${log_dir}/moss_${PORT}.log 2>&1 &"
CONF_EOF
    echo "[watchdog] Wrote default config to $CONF"
}

[ -s "$CONF" ] || write_default_conf

# A listening socket only proves the port is bound; a process whose event loop
# is wedged keeps the socket and never answers. /health exercises the loop.
# Require two consecutive failures so one slow response is not a restart.
declare -A HEALTH_FAILS=()
HEALTH_FAIL_LIMIT=2
# Services skipped because their start dir is not installed on this box; logged
# once instead of a DOWN/FAILED pair every loop.
declare -A SKIPPED_MISSING_DIR=()

port_is_listening() {
    if command -v ss >/dev/null 2>&1; then
        ss -tln 2>/dev/null | grep -q ":${1} "
    elif command -v lsof >/dev/null 2>&1; then
        lsof -iTCP:"$1" -sTCP:LISTEN >/dev/null 2>&1
    else
        return 1
    fi
}

port_is_healthy() {
    local port=$1
    http_proxy="" https_proxy="" no_proxy="127.0.0.1,localhost" \
        curl -fsS -m 5 -o /dev/null "http://127.0.0.1:${port}/health" 2>/dev/null
}

restart_service() {
    local port=$1 cmd=$2 reason=$3
    echo "[watchdog] $(date '+%Y-%m-%d %H:%M:%S') Port $port $reason — restarting..."
    # Clear every uvicorn process configured for this exact port. A failed or
    # superseded process may no longer own the listening socket while its
    # background poll loops keep running (and can duplicate recovery prompts).
    # Match argv, not just the listener, without touching dev MOSS ports.
    local pids pid
    pids="$(
        for proc in /proc/[0-9]*; do
            [ -r "$proc/cmdline" ] || continue
            argv="$(tr '\0' ' ' < "$proc/cmdline" 2>/dev/null)"
            case "$argv" in
                *"uvicorn moss.app:app"*"--port ${port}"*) basename "$proc" ;;
            esac
        done
    )"
    if [ -n "$pids" ]; then
        kill $pids 2>/dev/null || true
        sleep 2
        for pid in $pids; do
            kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null || true
        done
    fi
    eval "$cmd"
    sleep 3
    if port_is_listening "$port"; then
        echo "[watchdog] $(date '+%Y-%m-%d %H:%M:%S') Port $port restarted OK"
    else
        echo "[watchdog] $(date '+%Y-%m-%d %H:%M:%S') Port $port FAILED to restart"
    fi
    HEALTH_FAILS[$port]=0
}

check_and_restart() {
    local port=$1 cmd_var="SERVICE_$1"
    local cmd="${!cmd_var}"
    if [ -z "$cmd" ]; then return; fi

    # Optional services may be configured in the shared services.conf without
    # being installed on this box. Their start command begins with `cd <dir> &&`,
    # and with <dir> missing the restart can never succeed — skip it (logging
    # only once) instead of emitting a "DOWN — restarting" / "FAILED to restart"
    # pair every 30s.
    local _head="${cmd%%&&*}" _dir
    if [[ "$_head" =~ ^[[:space:]]*cd[[:space:]]+(.+)$ ]]; then
        _dir="${BASH_REMATCH[1]}"
        # Drop quotes and the whitespace before `&&`.
        _dir="${_dir%\"}"; _dir="${_dir#\"}"
        _dir="${_dir%"${_dir##*[![:space:]]}"}"
        case "$_dir" in \$*) _dir="$(eval printf '%s' "$_dir" 2>/dev/null)" ;; esac
        if [ -n "$_dir" ] && [ ! -d "$_dir" ]; then
            if [ -z "${SKIPPED_MISSING_DIR[$port]:-}" ]; then
                echo "[watchdog] $(date '+%Y-%m-%d %H:%M:%S') Port $port skipped — not installed here ($_dir missing)"
                SKIPPED_MISSING_DIR[$port]=1
            fi
            return
        fi
    fi

    if ! port_is_listening "$port"; then
        restart_service "$port" "$cmd" "DOWN"
        return
    fi

    if port_is_healthy "$port"; then
        HEALTH_FAILS[$port]=0
        return
    fi

    HEALTH_FAILS[$port]=$(( ${HEALTH_FAILS[$port]:-0} + 1 ))
    local fails=${HEALTH_FAILS[$port]}
    if [ "$fails" -ge "$HEALTH_FAIL_LIMIT" ]; then
        restart_service "$port" "$cmd" "listening but /health failed ${fails}x"
    else
        echo "[watchdog] $(date '+%Y-%m-%d %H:%M:%S') Port $port /health failed (${fails}/${HEALTH_FAIL_LIMIT})"
    fi
}

check_ttyd() {
    # ttyd backs MOSS's /terminal/ reverse proxy on 127.0.0.1:7681.
    local port=7681 bin=""
    bin="$(command -v ttyd 2>/dev/null || true)"
    [ -z "$bin" ] && [ -x "$PROJECT_DIR/bin/ttyd" ] && bin="$PROJECT_DIR/bin/ttyd"
    [ -n "$bin" ] && [ -x "$bin" ] || return
    if port_is_listening "$port"; then
        pgrep -f "ttyd .*ttyd_attach_session\.sh" >/dev/null 2>&1 && return
        echo "[watchdog] $(date '+%Y-%m-%d %H:%M:%S') ttyd (:$port) has no attach wrapper — replacing..."
        local stale=""
        if command -v ss >/dev/null 2>&1; then
            stale=$(ss -tlnp 2>/dev/null | grep ":$port " | sed -nE 's/.*pid=([0-9]+).*/\1/p' | sort -u)
        elif command -v lsof >/dev/null 2>&1; then
            stale=$(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null | sort -u)
        fi
        [ -n "$stale" ] && kill $stale 2>/dev/null
        sleep 1
    else
        echo "[watchdog] $(date '+%Y-%m-%d %H:%M:%S') ttyd (:$port) DOWN — restarting..."
    fi
    local ttyd_log="/tmp/moss_ttyd_$(id -u).log"
    if ! [ -w "/tmp" ] || [ "$(df -Pk /tmp 2>/dev/null | awk 'NR==2 {print $4}')" -lt 51200 ] 2>/dev/null; then
        mkdir -p "$MOSS_HOME/logs" 2>/dev/null || true
        ttyd_log="$MOSS_HOME/logs/moss_ttyd_$(id -u).log"
    fi
    nohup "$bin" -i 127.0.0.1 -p "$port" -b /terminal -O -W \
        -t disableLeaveAlert=true \
        -t 'fontFamily=Menlo, Monaco, Consolas, \"Noto Sans Mono CJK SC\", \"Microsoft YaHei\", \"PingFang SC\", \"WenQuanYi Micro Hei\", monospace' \
        -a "$PROJECT_DIR/scripts/ttyd_attach_session.sh" > "$ttyd_log" 2>&1 &
}

while true; do
    # Re-source config every loop — picks up changes without restart
    source "$CONF" 2>/dev/null

    check_and_restart "${MOSS_PORT:-8602}"
    check_ttyd

    sleep "$INTERVAL"
done
