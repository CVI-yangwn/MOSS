#!/usr/bin/env bash
# Link repo-managed skills into explicitly configured directories.
#
# Set MOSS_SKILL_SYMLINK_DIRS to a comma-separated list. Empty means no global or
# shared symlink tree is created; owner-scoped harness homes get skills from
# moss.agent_secrets.launch_env instead.

set -u

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

if [ -z "${MOSS_SKILL_SYMLINK_DIRS:-}" ]; then
    echo "[sync_skill_dirs] No MOSS_SKILL_SYMLINK_DIRS configured; skipping."
    exit 0
fi

_is_managed_dir() {
    [ -d "$1" ] && [ -f "$1/.moss_skill_link" ]
}

_install_skill() {
    local target="$1"
    local dest="$2"
    if [ -L "$dest" ] || _is_managed_dir "$dest"; then
        rm -rf "$dest"
    elif [ -e "$dest" ]; then
        echo "[sync_skill_dirs] WARN: $dest exists and is unmanaged; skipping" >&2
        return 1
    fi

    if [ -f "$target/SKILL.md" ]; then
        ln -sfn "$target" "$dest"
        return 0
    fi
    if [ ! -f "$target/skill.md" ]; then
        echo "[sync_skill_dirs] WARN: $target has no SKILL.md; skipping" >&2
        return 1
    fi

    mkdir -p "$dest"
    : > "$dest/.moss_skill_link"
    for child in "$target"/* "$target"/.[!.]* "$target"/..?*; do
        [ -e "$child" ] || continue
        local base
        base="$(basename "$child")"
        [ "$base" = "skill.md" ] || [ "$base" = "SKILL.md" ] || ln -sfn "$child" "$dest/$base"
    done
    ln -sfn "$target/skill.md" "$dest/SKILL.md"
}

_sync_one_dir() {
    local skills_dst="$1"
    [ -n "$skills_dst" ] || return 0
    skills_dst="${skills_dst/#\~/$HOME}"
    mkdir -p "$skills_dst"

    local count=0
    local seen_names=" "
    for source_dir in "$REPO_DIR/skills" "$REPO_DIR/.claude/skills"; do
        [ -d "$source_dir" ] || continue
        for skill in "$source_dir"/*; do
            [ -e "$skill" ] || continue
            local name
            name="$(basename "$skill")"
            [ "$name" = ".system" ] && continue
            case "$seen_names" in
                *" $name "*) continue ;;
            esac
            seen_names="$seen_names$name "
            local target
            target="$(readlink -f "$skill")"
            [ -d "$target" ] || continue
            _install_skill "$target" "$skills_dst/$name" || continue
            count=$((count + 1))
        done
    done
    echo "[sync_skill_dirs] Shared $count skill links -> $skills_dst"
}

IFS=',' read -r -a _moss_skill_dirs <<< "$MOSS_SKILL_SYMLINK_DIRS"
for dir in "${_moss_skill_dirs[@]}"; do
    dir="${dir#"${dir%%[![:space:]]*}"}"
    dir="${dir%"${dir##*[![:space:]]}"}"
    _sync_one_dir "$dir"
done
