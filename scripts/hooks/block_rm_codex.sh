#!/bin/bash
# Codex PreToolUse hook: block destructive rm under danger-full-access / never.
# Mirrors block_rm.sh (the Claude hook) so Codex and Claude behave symmetrically.
#
# Codex PreToolUse protocol (Claude-Code-compatible): JSON on stdin with
# tool_name + tool_input.command; to block, print a hookSpecificOutput with
# permissionDecision "deny" + a non-empty reason, and exit 0.

INPUT=$(cat)
CMD=$(echo "$INPUT" | python3 -c "import sys,json
try:
    d=json.load(sys.stdin); ti=d.get('tool_input',{})
    print(ti.get('command','') if isinstance(ti,dict) else '')
except Exception:
    print('')" 2>/dev/null)

allow() { exit 0; }

[ -z "$CMD" ] && allow

# Same matcher as the Claude hook: rm in command position (start / after a
# separator / inside $() or backticks), incl. sudo rm and git rm; not npm/chrm/
# echo rm/rmdir/rm_helper.py.
if echo "$CMD" | grep -qE '(^|[;&|`]|&&|\|\||\$\()[[:space:]]*(sudo[[:space:]]+)?rm([[:space:]]|$)' \
   || echo "$CMD" | grep -qE '(^|[;&|`]|&&|\|\||\$\()[[:space:]]*git[[:space:]]+rm([[:space:]]|$)'; then
    cat <<'JSON'
{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"'rm' is fenced in this environment. Ask the user to delete manually, or move the target aside instead."}}
JSON
    exit 0
fi

# AFS/HDFS deletes are just as destructive as local rm. Fence both common
# forms, including options before the subcommand.
if echo "$CMD" | grep -qE '(^|[;&|`]|&&|\|\||\$\()[[:space:]]*(hadoop|hdfs)[[:space:]]+[^;&|`]*[[:space:]](fs|dfs)[[:space:]]+[^;&|`]*-(rm|rmr)([[:space:]]|$)' \
   || echo "$CMD" | grep -qE '(^|[;&|`]|&&|\|\||\$\()[[:space:]]*(hadoop|hdfs)[[:space:]]+(fs|dfs)[[:space:]]+[^;&|`]*-(rm|rmr)([[:space:]]|$)'; then
    cat <<'JSON'
{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"AFS/HDFS delete is fenced in this environment. Ask the user to confirm and run the exact delete manually, or move the target aside instead."}}
JSON
    exit 0
fi

allow
