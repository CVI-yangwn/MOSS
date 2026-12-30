#!/bin/bash
# Restart MOSS without installing dependencies, fetching code, or
# running bootstrap's config flow.
#
# Usage:
#   bash scripts/restart_moss.sh
#   MOSS_PORT=8602 APP_PYTHON=/usr/bin/python3 bash scripts/restart_moss.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
_CLI_MOSS_PORT="${MOSS_PORT:-}"
_CLI_MOSS_HOST="${MOSS_HOST:-}"
MOSS_HOST_USER="$(id -un 2>/dev/null || whoami 2>/dev/null || echo shared)"
export MOSS_DEFAULT_USER="${MOSS_DEFAULT_USER:-$MOSS_HOST_USER}"
export MOSS_HOME="${MOSS_HOME:-$HOME/.moss}"
export MOSS_AGENT_HOMES_DIR="${MOSS_AGENT_HOMES_DIR:-$MOSS_HOME/agent_homes}"
if [ -f "$MOSS_HOME/env.sh" ]; then
    # shellcheck disable=SC1090
    source "$MOSS_HOME/env.sh"
fi
PORT="${_CLI_MOSS_PORT:-${MOSS_PORT:-8602}}"
HOST="${_CLI_MOSS_HOST:-${MOSS_HOST:-0.0.0.0}}"
export MOSS_TOOL_HOME="${MOSS_TOOL_HOME:-$MOSS_HOME/tools}"
export NVM_DIR="${NVM_DIR:-$MOSS_TOOL_HOME/nvm}"
export PATH="$MOSS_TOOL_HOME/npm-global/bin:$MOSS_TOOL_HOME/bin:$MOSS_TOOL_HOME/node/bin:$PATH"
if [ -s "$NVM_DIR/nvm.sh" ]; then
    # shellcheck disable=SC1090
    source "$NVM_DIR/nvm.sh" 2>/dev/null || true
fi
if [ -f "$MOSS_HOME/app_python.sh" ]; then
    source "$MOSS_HOME/app_python.sh"
fi
if [ -z "${APP_PYTHON:-}" ] || [ ! -x "${APP_PYTHON:-}" ]; then
    if [ -x "$MOSS_HOME/venv/bin/python" ]; then
        APP_PYTHON="$MOSS_HOME/venv/bin/python"
    else
        APP_PYTHON="$(command -v python3 2>/dev/null || echo /usr/bin/python3)"
    fi
fi
_RESTART_RUN_DIR="/tmp"
if ! [ -w "/tmp" ] || [ "$(df -Pk /tmp 2>/dev/null | awk 'NR==2 {print $4}')" -lt 51200 ] 2>/dev/null; then
    _RESTART_RUN_DIR="$MOSS_HOME/logs"
    mkdir -p "$_RESTART_RUN_DIR" 2>/dev/null || true
fi
LOG_FILE="${LOG_FILE:-${_RESTART_RUN_DIR}/moss_${PORT}.log}"
PID_FILE="${PID_FILE:-${_RESTART_RUN_DIR}/moss_${PORT}.pid}"

SHARED_HTTP_PROXY_DEFAULT="${SHARED_HTTP_PROXY_DEFAULT:-}"
SHARED_NO_PROXY_DEFAULT="127.0.0.1,localhost,10.0.0.0/8,10.*"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
RED='\033[0;31m'
NC='\033[0m'

info() { echo -e "${CYAN}[moss-restart]${NC} $1"; }
ok() { echo -e "${GREEN}[moss-restart]${NC} $1"; }
warn() { echo -e "${YELLOW}[moss-restart]${NC} $1"; }
err() { echo -e "${RED}[moss-restart]${NC} $1" >&2; }

apply_proxy_defaults() {
    local proxy="${HTTP_PROXY:-${http_proxy:-$SHARED_HTTP_PROXY_DEFAULT}}"
    if [ -n "$proxy" ]; then
        export HTTP_PROXY="$proxy"
        export HTTPS_PROXY="${HTTPS_PROXY:-$proxy}"
        export http_proxy="${http_proxy:-$proxy}"
        export https_proxy="${https_proxy:-$proxy}"
    fi
    export no_proxy="${no_proxy:-$SHARED_NO_PROXY_DEFAULT}"
    export NO_PROXY="${NO_PROXY:-$no_proxy}"
}

python_deps_ok() {
    "$APP_PYTHON" -c "import moss, uvicorn, fastapi, httpx, websockets, multipart, requests, mcp, cryptography, yaml" >/dev/null 2>&1
}

check_python_deps() {
    if ! python_deps_ok; then
        err "Python dependencies are missing for $APP_PYTHON."
        err "Restart never installs packages or fetches code; run bootstrap once to repair the environment."
        err "Required imports: moss, uvicorn, fastapi, httpx, websockets, multipart, requests, mcp, cryptography, yaml"
        exit 1
    fi
}

list_listener_pids() {
    if command -v ss >/dev/null 2>&1; then
        ss -tlnp 2>/dev/null \
            | awk -v port=":${PORT}" '$4 ~ port"$" {print}' \
            | sed -nE 's/.*pid=([0-9]+).*/\1/p' \
            | sort -u || true
    elif command -v lsof >/dev/null 2>&1; then
        lsof -tiTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | sort -u || true
    fi
}

list_stale_pids() {
    ps -eo pid,args \
        | awk -v port="$PORT" '
            /[u]vicorn moss\.app:app/ && /--port/ {
                for (i = 1; i <= NF; i++) {
                    if ($i == "--port" && (i + 1) <= NF && $(i + 1) == port) {
                        print $1
                    }
                }
            }
        ' \
        | sort -u || true
}

stop_old_processes() {
    local pids
    pids="$( { list_listener_pids; list_stale_pids; } | sort -u | tr '\n' ' ' )"
    if [ -z "${pids// }" ]; then
        return
    fi
    warn "Stopping old MOSS process(es) on port $PORT: $pids"
    kill $pids 2>/dev/null || true
    sleep 1
    local alive=""
    for pid in $pids; do
        if kill -0 "$pid" 2>/dev/null; then
            alive="$alive $pid"
        fi
    done
    if [ -n "${alive// }" ]; then
        warn "Force stopping stale process(es):$alive"
        kill -9 $alive 2>/dev/null || true
        sleep 1
    fi
}

start_service() {
    cd "$PROJECT_DIR"
    : > "$LOG_FILE"
    if command -v setsid >/dev/null 2>&1; then
        setsid "$APP_PYTHON" -m uvicorn moss.app:app \
            --host "$HOST" --port "$PORT" \
            > "$LOG_FILE" 2>&1 < /dev/null &
    else
        nohup "$APP_PYTHON" -m uvicorn moss.app:app \
            --host "$HOST" --port "$PORT" \
            > "$LOG_FILE" 2>&1 < /dev/null &
    fi
    echo $! > "$PID_FILE"
}

wait_ready() {
    local url="http://127.0.0.1:${PORT}/health"
    for _ in $(seq 1 20); do
        if curl --noproxy '*' -skf --max-time 2 "$url" >/dev/null 2>&1; then
            sleep 1
            if curl --noproxy '*' -skf --max-time 2 "$url" >/dev/null 2>&1; then
                return 0
            fi
        fi
        sleep 0.5
    done
    return 1
}

main() {
    apply_proxy_defaults
    check_python_deps
    stop_old_processes
    info "Starting MOSS on port $PORT"
    start_service
    if wait_ready; then
        local display_host
        if [ "$HOST" = "127.0.0.1" ]; then
            display_host="127.0.0.1"
        else
            display_host="$(hostname -i 2>/dev/null | awk '{print $1}')"
            [ -n "$display_host" ] || display_host="127.0.0.1"
        fi
        ok "MOSS ready: http://${display_host}:${PORT} (bind: ${HOST}:${PORT})"
        ok "PID $(cat "$PID_FILE"), log $LOG_FILE"
    else
        err "MOSS failed health check. Recent log:"
        tail -80 "$LOG_FILE" >&2 || true
        exit 1
    fi
}

main "$@"
