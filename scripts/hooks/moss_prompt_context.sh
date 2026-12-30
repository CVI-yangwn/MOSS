#!/usr/bin/env bash
# UserPromptSubmit hook: keep Codex tmux pane -> thread binding up to date.
#
# Prompt-time context/rule injection was intentionally removed so user prompts
# stay clean and unpolluted. This hook emits nothing to stdout.

set -u

if [ "${CC_AGENT_TYPE:-}" = "codex" ] && [ -n "${TMUX_PANE:-}" ]; then
    REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
    INPUT="$(cat)"
    printf '%s' "$INPUT" | python3 "$REPO_DIR/scripts/hooks/moss_codex_pane_binding.py" 2>/dev/null || true
fi

exit 0
