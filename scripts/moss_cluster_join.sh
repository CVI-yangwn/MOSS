#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage:
  bash scripts/moss_cluster_join.sh <peer-moss-url> [--url <local-moss-url>] [--token <cluster-token>] [--port <local-port>]

Examples:
  bash scripts/moss_cluster_join.sh http://192.0.2.10:8602
  MOSS_CLUSTER_SECRET=... bash scripts/moss_cluster_join.sh http://192.0.2.10:8602 --port 8602

This script runs on the node being added. Local MOSS must already be running.
EOF
}

remote_url=""
local_url="${MOSS_URL:-}"
token="${MOSS_CLUSTER_SECRET:-}"
port="${MOSS_PORT:-8602}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --url)
      local_url="${2:-}"
      shift 2
      ;;
    --token)
      token="${2:-}"
      shift 2
      ;;
    --port)
      port="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --*)
      echo "Unknown option: $1" >&2
      usage
      exit 2
      ;;
    *)
      if [[ -z "$remote_url" ]]; then
        remote_url="$1"
      else
        echo "Unexpected argument: $1" >&2
        usage
        exit 2
      fi
      shift
      ;;
  esac
done

if [[ -z "$remote_url" ]]; then
  usage
  exit 2
fi

python_bin="${APP_PYTHON:-}"
if [[ -z "$python_bin" ]]; then
  if command -v python3.10 >/dev/null 2>&1; then
    python_bin=python3.10
  else
    python_bin=python3
  fi
fi

if [[ -z "$local_url" ]]; then
  ip="$(hostname -i 2>/dev/null | awk '{print $1}')"
  if [[ -z "$ip" ]]; then ip="127.0.0.1"; fi
  local_url="http://${ip}:${port}"
fi

local_probe_url="${local_url}"
if [[ "$local_probe_url" != http://127.0.0.1:* && "$local_probe_url" != http://localhost:* ]]; then
  local_probe_url="http://127.0.0.1:${port}"
fi

echo "[moss-cluster] local:  ${local_url}"
echo "[moss-cluster] peer:   ${remote_url}"

if ! curl -fsS --max-time 3 "${local_probe_url}/api/cluster/status" >/dev/null; then
  if curl -fsS --max-time 3 "${local_probe_url}/api/sessions?include_codex=false" >/dev/null 2>&1 \
      || curl -fsS --max-time 3 "${local_probe_url}/api/auth/me" >/dev/null 2>&1; then
    echo "[moss-cluster] local MOSS is reachable at ${local_probe_url}, but it does not expose /api/cluster/status." >&2
    echo "[moss-cluster] pull latest moss and restart this node, then re-run:" >&2
    echo "  git pull --ff-only" >&2
    echo "  bash scripts/restart_moss.sh" >&2
  else
    echo "[moss-cluster] local MOSS is not reachable at ${local_probe_url}" >&2
    echo "[moss-cluster] start it first, for example:" >&2
    echo "  MOSS_PORT=${port} MOSS_ADVERTISE_URL=${local_url} bash scripts/restart_moss.sh" >&2
  fi
  exit 1
fi

payload="$("$python_bin" - "$remote_url" "$token" <<'PY'
import json
import sys

print(json.dumps({"url": sys.argv[1], "token": sys.argv[2]}))
PY
)"
curl -fsS --max-time 20 -H 'content-type: application/json' --data-binary "$payload" "${local_probe_url}/api/cluster/join-remote"
echo
echo "[moss-cluster] joined. Current cluster:"
curl -fsS --max-time 10 "${local_probe_url}/api/cluster/status"
echo
