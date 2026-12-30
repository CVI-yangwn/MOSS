#!/bin/bash
# Hot-update Claude Code CLI to latest version
# Usage: bash scripts/update_claude.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

GREEN='\033[0;32m'; CYAN='\033[0;36m'; NC='\033[0m'
info() { echo -e "${CYAN}[update]${NC} $1"; }
ok()   { echo -e "${GREEN}[update]${NC} $1"; }

# Load proxy from secrets if available
APP_PYTHON="${APP_PYTHON:-/bin/python3}"
eval "$($APP_PYTHON "$SCRIPT_DIR/secrets_manager.py" export 2>/dev/null)" 2>/dev/null || true

PROXY="${HTTP_PROXY:-}"

current=$(claude --version 2>/dev/null | grep -oP '[\d.]+' | head -1)
info "Current version: ${current:-not installed}"

info "Checking latest version..."
if [ -n "$PROXY" ]; then
  latest=$(http_proxy="$PROXY" https_proxy="$PROXY" npm info @anthropic-ai/claude-code version 2>/dev/null)
else
  latest=$(npm info @anthropic-ai/claude-code version 2>/dev/null)
fi
info "Latest version:  ${latest:-unknown}"

if [ "$current" = "$latest" ]; then
    ok "Already up to date (v$current)"
    exit 0
fi

info "Updating Claude Code: v${current} → v${latest}..."
if [ -n "$PROXY" ]; then
  http_proxy="$PROXY" https_proxy="$PROXY" npm update -g @anthropic-ai/claude-code
else
  npm update -g @anthropic-ai/claude-code
fi

new_ver=$(claude --version 2>/dev/null | grep -oP '[\d.]+' | head -1)
ok "Updated to v${new_ver}"

# Notify running sessions via MOSS
if curl -sf --max-time 2 http://127.0.0.1:8602/api/sessions > /dev/null 2>&1; then
    info "Notifying active sessions..."
    echo "Claude Code updated to v${new_ver}. Restart sessions to use new features."
fi
