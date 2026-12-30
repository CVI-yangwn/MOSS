#!/usr/bin/env bash
# PreToolUse Bash hook: enforce MOSS/PaddleJob local-service guardrails.
#
# Blocks the common failure modes the user repeatedly corrected:
# - python -m http.server / SimpleHTTPRequestHandler
# - serving with localhost/127.0.0.1 only
# - launching a web/dev server outside 8000-8999
# - launching a web/dev server without explicit 0.0.0.0 and 8xxx port
#
# Matching runs against a "code view": quoted strings and heredoc bodies are
# removed first, and server tokens must sit in command position. Without that,
# merely *mentioning* a server is indistinguishable from starting one --
# `grep -iE 'fast|uvicorn' x` and a heredoc calling
# importlib.util.find_spec("fastapi") both looked like launches (the quote's
# `|` read as a pipe, the word right after it read as the command), so
# dependency checks got denied. Quoted bodies of `bash -c` / `eval` stay in
# the view so real launches hidden in a shell payload are still caught.

set -u

INPUT="$(cat)"
CMD="$(EVENT_JSON="$INPUT" python3 -c '
import json
import os
import sys

try:
    data = json.loads(os.environ.get("EVENT_JSON", "{}"))
except Exception:
    data = {}

tool_input = data.get("tool_input")
if not isinstance(tool_input, dict):
    tool_input = data.get("toolInput")
if not isinstance(tool_input, dict):
    tool_input = data.get("input")
if not isinstance(tool_input, dict):
    tool_input = {}

for key in ("command", "cmd", "script"):
    value = tool_input.get(key)
    if isinstance(value, str):
        print(value)
        break
')"

allow() {
    if [ "${MOSS_HOOK_JSON_ALLOW:-}" = "1" ]; then
        printf '{"decision":"allow"}\n'
    fi
    exit 0
}

deny() {
    local reason="$1"
    if [ "${MOSS_HOOK_CODEX:-}" = "1" ]; then
        REASON="$reason" python3 - <<'PY'
import json
import os
reason = os.environ["REASON"]
print(json.dumps({
    "decision": "deny",
    "reason": reason,
    "hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    },
}))
PY
        exit 0
    fi
    if [ "${MOSS_HOOK_JSON_DENY:-}" = "1" ]; then
        REASON="$reason" python3 - <<'PY'
import json
import os
print(json.dumps({"decision": "deny", "reason": os.environ["REASON"]}))
PY
    fi
    echo "BLOCKED by MOSS local-service guard: $reason" >&2
    echo "Command: $CMD" >&2
    exit 2
}

[ -z "$CMD" ] && allow

# Code view: what the shell would actually execute, lowercased, with quoted
# strings and heredoc bodies dropped. Shell payloads (`bash -c "..."`,
# `python -c "..."`, `eval "..."`) are re-added as their own lines so the
# command-position anchors still see them.
CODE="$(COMMAND_TEXT="$CMD" python3 -c '
import os
import re

text = os.environ.get("COMMAND_TEXT", "")


def strip_heredocs(t):
    lines = t.split("\n")
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        m = re.search(r"<<-?\s*[\x27\"]?([A-Za-z_][A-Za-z0-9_]*)[\x27\"]?", line)
        if m:
            tag = m.group(1)
            i += 1
            while i < len(lines) and lines[i].strip() != tag:
                i += 1
        i += 1
    return "\n".join(out)


def split_quotes(t):
    code = []
    payloads = []
    i = 0
    n = len(t)
    while i < n:
        ch = t[i]
        if ch in "\x27\"":
            j = i + 1
            while j < n and t[j] != ch:
                j += 1
            inner = t[i + 1:j]
            prefix = t[:i].rstrip()
            # Keep the body of a shell/`-c` payload; drop everything else.
            if re.search(r"(?:^|\s)(?:-c|-e|--command|eval)$", prefix):
                payloads.append(inner)
            code.append(" ")
            i = j + 1
        else:
            code.append(ch)
            i += 1
    return "".join(code), payloads


code, payloads = split_quotes(strip_heredocs(text))
view = code + "\n" + "\n".join(payloads)
print(view.lower())
')"

# A server token only counts in command position: start of a command, after a
# separator, optionally behind env assignments / wrappers / a path prefix.
CMD_POS='(^|[;&|`(]|&&|\|\|)[[:space:]]*(([A-Za-z_][A-Za-z0-9_]*=[^[:space:];&|`]*|sudo|env|nohup|exec|time|command|stdbuf|nice|xargs)[[:space:]]+)*([^[:space:];&|`]*/)?'

if printf '%s' "$CODE" | grep -qE "${CMD_POS}(python[0-9.]*[[:space:]]+-m[[:space:]]+http\.server|simplehttprequesthandler)"; then
    deny "Do not use python -m http.server/SimpleHTTPRequestHandler on PaddleJob. Use local-file-share for a file, or local-service-publish with the project environment."
fi

SERVER_PATTERN="${CMD_POS}(npm[[:space:]]+run[[:space:]]+dev|pnpm[[:space:]]+dev|yarn[[:space:]]+dev|vite|next[[:space:]]+dev|uvicorn|streamlit[[:space:]]+run|gradio|flask[[:space:]]+run|http-server|serve[[:space:]]+-|python[0-9.]*[[:space:]]+-m[[:space:]]+(uvicorn|streamlit|flask))"

if ! printf '%s' "$CODE" | grep -qE "$SERVER_PATTERN"; then
    allow
fi

if printf '%s' "$CODE" | grep -qE '(^|[^0-9])127\.0\.0\.1([^0-9]|$)|(^|[^a-z0-9_-])localhost([^a-z0-9_-]|$)|--host[=[:space:]]+(127\.0\.0\.1|localhost)|--bind[=[:space:]]+(127\.0\.0\.1|localhost)'; then
    deny "Local web services must bind 0.0.0.0 and report the first hostname -i address, not localhost/127.0.0.1."
fi

PORTS="$(COMMAND_TEXT="$CODE" python3 -c '
import re
import os
import sys

text = os.environ.get("COMMAND_TEXT", "")
ports = set()
for pat in (
    r"(?:--port|--listen|--bind|--host|:)\s*=?\s*(\d{2,5})",
    r"\b-p\s+(\d{2,5})",
    r"\bport\s*=\s*(\d{2,5})",
):
    for match in re.finditer(pat, text):
        ports.add(match.group(1))
print(" ".join(sorted(ports)))
')"

HAS_8XXX=0
HAS_NON_8XXX=0
for port in $PORTS; do
    case "$port" in
        8???) HAS_8XXX=1 ;;
        *) HAS_NON_8XXX=1 ;;
    esac
done

if [ "$HAS_NON_8XXX" = "1" ] && [ "$HAS_8XXX" != "1" ]; then
    deny "Local visualization/web service ports must be in 8000-8999. Choose an unused 8xxx port and verify it with curl --noproxy '*'."
fi

if [ "$HAS_8XXX" != "1" ] || ! printf '%s' "$CODE" | grep -qE '0\.0\.0\.0|--host[=[:space:]]+0|--bind[=[:space:]]+0'; then
    deny "Use local-service-publish: launch with an explicit unused 8xxx port and bind 0.0.0.0 before giving the user a URL."
fi

allow
