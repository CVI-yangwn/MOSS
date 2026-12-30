#!/bin/bash
# Start a Claude Code session inside a tmux pane.
# Usage: ./start_claude_tmux.sh [session_name] [working_dir] [resume_session_id]
#
# Examples:
#   ./start_claude_tmux.sh moss    # new session in current dir
#   ./start_claude_tmux.sh moss /path/to/project
#   ./start_claude_tmux.sh moss /path/to/project abc-123  # resume session

SESSION_NAME="${1:-claude}"
WORK_DIR="${2:-$(pwd)}"
RESUME_ID="${3:-}"
REAL_HOME="${HOME:-$(eval echo ~)}"

# Collect Claude-related env vars to forward into tmux (skip proxy vars)
ENV_VARS=""
for var in ANTHROPIC_BASE_URL ANTHROPIC_AUTH_TOKEN ANTHROPIC_MODEL \
           ANTHROPIC_DEFAULT_SONNET_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL \
           CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC \
           CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS \
           SYS_PROXY_HOST SYS_PROXY_PORT \
           NO_PROXY no_proxy; do
    val="${!var}"
    if [ -n "$val" ]; then
        ENV_VARS="${ENV_VARS}export ${var}='${val}'; "
    fi
done

# Build claude command
CLAUDE_CMD="cd '${WORK_DIR}' && claude"
if [ -n "$RESUME_ID" ]; then
    CLAUDE_CMD="$CLAUDE_CMD -r '${RESUME_ID}'"
fi

# Check if tmux session already exists
if tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
    echo "tmux session '$SESSION_NAME' already exists. Attaching..."
    tmux attach -t "$SESSION_NAME"
else
    echo "Creating tmux session '$SESSION_NAME' with Claude Code in $WORK_DIR"
    tmux new-session -d -s "$SESSION_NAME" -c "$WORK_DIR"
    # Wait for shell to initialize (zsh with plugins takes ~1s)
    sleep 1.5
    # Set HOME, source rc, export env — all in one command
    tmux send-keys -t "$SESSION_NAME" "export HOME='${REAL_HOME}' && source '${REAL_HOME}/.bashrc' 2>/dev/null && export HOME='${REAL_HOME}' && ${ENV_VARS}true" Enter
    sleep 1.0
    tmux send-keys -t "$SESSION_NAME" "$CLAUDE_CMD" Enter
    echo "Session created. Attach with: tmux attach -t $SESSION_NAME"
    echo "Or manage via MOSS web UI."
fi
