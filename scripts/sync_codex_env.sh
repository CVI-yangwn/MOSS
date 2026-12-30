#!/bin/bash
# MOSS startup duty: share repo skills with all Codex sessions for this user.
#
# Codex discovers global user skills from $HOME/.agents/skills. Each skill must
# expose SKILL.md; a few historical MOSS skills use skill.md, so this
# script creates a lightweight mirror for those instead of rewriting sources.

set -u

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

if [ "${MOSS_ENABLE_GLOBAL_SKILL_SYNC:-0}" != "1" ]; then
    echo "[sync_codex_env] Global Codex sync disabled; owner-scoped CODEX_HOME is used for MOSS sessions."
    echo "[sync_codex_env] Set MOSS_ENABLE_GLOBAL_SKILL_SYNC=1 to run the legacy global sync."
    exit 0
fi

SKILLS_DST="${CODEX_SKILLS_DST:-$HOME/.agents/skills}"
LEGACY_DST="$HOME/.codex/skills"

mkdir -p "$SKILLS_DST"

_is_managed_dir() {
    [ -d "$1" ] && [ -f "$1/.moss_skill_link" ]
}

_replace_with_symlink() {
    local target="$1"
    local dest="$2"
    if [ -L "$dest" ] || _is_managed_dir "$dest"; then
        rm -rf "$dest"
    elif [ -e "$dest" ]; then
        echo "[sync_codex_env] WARN: $dest exists and is not managed; skipping" >&2
        return 1
    fi
    ln -sfn "$target" "$dest"
}

_mirror_lowercase_skill() {
    local target="$1"
    local dest="$2"
    if [ -L "$dest" ] || _is_managed_dir "$dest"; then
        rm -rf "$dest"
    elif [ -e "$dest" ]; then
        echo "[sync_codex_env] WARN: $dest exists and is not managed; skipping" >&2
        return 1
    fi

    mkdir -p "$dest"
    : > "$dest/.moss_skill_link"
    for child in "$target"/* "$target"/.[!.]* "$target"/..?*; do
        [ -e "$child" ] || continue
        local base
        base="$(basename "$child")"
        [ "$base" = "." ] || [ "$base" = ".." ] || [ "$base" = "skill.md" ] || [ "$base" = "SKILL.md" ] || ln -sfn "$child" "$dest/$base"
    done
    ln -sfn "$target/skill.md" "$dest/SKILL.md"
}

count=0
lowercase_count=0
seen_names=" "
for SKILLS_SRC in "$REPO_DIR/skills" "$REPO_DIR/.claude/skills"; do
    [ -d "$SKILLS_SRC" ] || continue
    for skill in "$SKILLS_SRC"/*; do
        [ -e "$skill" ] || continue
        name="$(basename "$skill")"
        [ "$name" = ".system" ] && continue
        case "$seen_names" in
            *" $name "*) continue ;;
        esac
        seen_names="$seen_names$name "
        target="$(readlink -f "$skill")"
        [ -d "$target" ] || continue

        if [ -f "$target/SKILL.md" ]; then
            _replace_with_symlink "$target" "$SKILLS_DST/$name" || continue
        elif [ -f "$target/skill.md" ]; then
            _mirror_lowercase_skill "$target" "$SKILLS_DST/$name" || continue
            lowercase_count=$((lowercase_count + 1))
        else
            echo "[sync_codex_env] WARN: $target has no SKILL.md; skipping" >&2
            continue
        fi
        count=$((count + 1))
    done
done

echo "[sync_codex_env] Shared $count skill links -> $SKILLS_DST ($lowercase_count lowercase SKILL.md mirrors)"

# Best-effort compatibility for older/local Codex builds that still inspect
# ~/.codex/skills. Keep .system intact and never delete unmanaged entries.
mkdir -p "$LEGACY_DST"
legacy_count=0
for skill in "$SKILLS_DST"/*; do
    [ -e "$skill" ] || continue
    name="$(basename "$skill")"
    [ "$name" = ".system" ] && continue
    dest="$LEGACY_DST/$name"
    if [ -L "$dest" ] || _is_managed_dir "$dest"; then
        rm -rf "$dest"
    elif [ -e "$dest" ]; then
        continue
    fi
    ln -sfn "$skill" "$dest"
    legacy_count=$((legacy_count + 1))
done
echo "[sync_codex_env] Mirrored $legacy_count skill links -> $LEGACY_DST (kept .system)"

# Keep Codex hook config in sync even when setup_codex.py is not run.
HOOKS_FILE="$HOME/.codex/hooks.json"
mkdir -p "$(dirname "$HOOKS_FILE")"
python3 - "$REPO_DIR" "$HOOKS_FILE" <<'PY'
import json
import os
import sys

repo_dir, hooks_file = sys.argv[1], sys.argv[2]
hooks_dir = os.path.join(repo_dir, "scripts", "hooks")
data = {
    "hooks": {
        "SessionStart": [
            {"hooks": [{"type": "command", "command": f"bash {os.path.join(hooks_dir, 'moss_session_start.sh')}"}]}
        ],
        "UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": f"bash {os.path.join(hooks_dir, 'moss_prompt_context.sh')}", "timeout": 5}]}
        ],
        "PreToolUse": [
            {"matcher": "Bash", "hooks": [
                {"type": "command", "command": f"bash {os.path.join(hooks_dir, 'block_rm_codex.sh')}"},
                {"type": "command", "command": f"MOSS_HOOK_CODEX=1 bash {os.path.join(hooks_dir, 'moss_bash_guard.sh')}"},
            ]}
        ],
    }
}
with open(hooks_file, "w", encoding="utf-8") as f:
    json.dump(data, f, indent=2)
    f.write("\n")
PY
echo "[sync_codex_env] Hooks refreshed -> $HOOKS_FILE"
