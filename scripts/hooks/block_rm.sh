#!/bin/bash
# PreToolUse hook (Bash): block destructive rm even under bypassPermissions /
# --dangerously-skip-permissions, where allow/deny permission rules are ignored.
#
# Claude Code calls this with the tool-call JSON on stdin. Exit 2 = block the
# call (stderr is shown to the agent). Exit 0 = allow.
#
# Policy: allow normal work, block `rm` that deletes files. We only stop the
# clearly-destructive shapes (rm -r / -f / globs / important paths), not every
# token containing "rm" (npm, chrm, etc.).

INPUT=$(cat)
CMD=$(echo "$INPUT" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('tool_input',{}).get('command',''))" 2>/dev/null)

[ -z "$CMD" ] && exit 0

# Match `rm` only in COMMAND position: at the start, or right after a shell
# separator (; && || | newline), optionally preceded by `sudo `. This catches
# `rm ...`, `ls && rm ...`, `foo; rm ...` but NOT rm as an argument (`echo rm`,
# `git rm`) or a substring (npm, chrm, rm_helper.py).
# Match `rm` in command position: start of line, after a shell separator
# (; && || | newline), inside $( ) or backticks, optionally `sudo `. Also catch
# `git rm` (deletes working-tree files). Does NOT match rm as a plain argument
# (`echo rm`), a substring (npm, chrm, rm_helper.py), or `rmdir`.
if echo "$CMD" | grep -qE '(^|[;&|`]|&&|\|\||\$\()[[:space:]]*(sudo[[:space:]]+)?rm([[:space:]]|$)' \
   || echo "$CMD" | grep -qE '(^|[;&|`]|&&|\|\||\$\()[[:space:]]*git[[:space:]]+rm([[:space:]]|$)'; then
    echo "🚫 BLOCKED: 'rm' is not permitted in this environment (dangerous mode is on but rm is fenced)." >&2
    echo "   Command: $CMD" >&2
    echo "   If deletion is truly required, ask the user to run it manually, or move the target aside instead." >&2
    exit 2
fi

exit 0
