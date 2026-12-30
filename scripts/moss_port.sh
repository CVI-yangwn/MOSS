#!/bin/bash
# Dynamically discover MOSS HTTP URL for the current OS user.
# Usage:
#   MOSS_URL=$(bash scripts/moss_port.sh)
#   source scripts/moss_port.sh  # exports MOSS_URL

_probe_moss_port() {
    local p="$1"
    [ -n "$p" ] || return 1
    env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY no_proxy='*' \
        curl -sf --max-time 2 "http://127.0.0.1:${p}/health" >/dev/null 2>&1
}

discover_moss_url() {
    # 1. Explicit env var override
    if [ -n "${MOSS_URL:-}" ]; then
        echo "$MOSS_URL"; return 0
    fi

    # 2. Prefer current user's registered port in $MOSS_HOME/ports.json
    local moss_home="${MOSS_HOME:-$HOME/.moss}"
    local reg_port=""
    if [ -f "$moss_home/ports.json" ]; then
        reg_port=$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("moss",""))' "$moss_home/ports.json" 2>/dev/null || true)
        if _probe_moss_port "$reg_port"; then
            echo "http://127.0.0.1:${reg_port}"; return 0
        fi
    fi

    # 3. Prefer a uvicorn moss.app process owned by the current OS user
    local me port
    me="$(id -un 2>/dev/null || whoami 2>/dev/null || true)"
    if [ -n "$me" ]; then
        while IFS= read -r port; do
            if _probe_moss_port "$port"; then
                echo "http://127.0.0.1:${port}"; return 0
            fi
        done < <(ps -u "$me" -o args= 2>/dev/null | awk '/[u]vicorn moss\.app/ {for(i=1;i<=NF;i++) if($i=="--port" && i+1<=NF) print $(i+1)}')
    fi

    # 4. Fallback: any local uvicorn moss.app process (only if current user runs none)
    while IFS= read -r port; do
        if _probe_moss_port "$port"; then
            echo "http://127.0.0.1:${port}"; return 0
        fi
    done < <(ps -eo args= 2>/dev/null | awk '/[u]vicorn moss\.app/ {for(i=1;i<=NF;i++) if($i=="--port" && i+1<=NF) print $(i+1)}')

    # 5. Scan legacy default ports (HTTP only)
    for port in 8602 8601; do
        if _probe_moss_port "$port"; then
            echo "http://127.0.0.1:${port}"; return 0
        fi
    done
    return 1
}

MOSS_URL=$(discover_moss_url)
[ -n "$MOSS_URL" ] && export MOSS_URL
[ "${BASH_SOURCE[0]}" = "$0" ] && echo "$MOSS_URL"
