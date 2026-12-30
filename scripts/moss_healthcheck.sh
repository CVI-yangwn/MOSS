#!/bin/bash
# MOSS health check — verify MOSS is reachable and healthy.
# Exit 0 = healthy, Exit 1 = unreachable/broken.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/moss_port.sh"

if [ -z "$MOSS_URL" ]; then
    echo "[moss-health] FAIL: MOSS unreachable"
    echo "[moss-health]   Debug: lsof -iTCP -sTCP:LISTEN | grep 860  (or: ss -tlnp | grep 860)"
    exit 1
fi

health=$(curl --noproxy '*' -sf "${MOSS_URL}/health")
if [ $? -ne 0 ]; then
    echo "[moss-health] FAIL: Health endpoint not responding at ${MOSS_URL}/health"
    exit 1
fi

echo "[moss-health] OK: MOSS at ${MOSS_URL} | ${health}"
