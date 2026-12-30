"""Discovering Claude Code skills."""

import os

from ..paths import CANDIDATE_HOMES


def _parse_skill_frontmatter(filepath: str) -> dict | None:
    """Parse YAML frontmatter from a skill/command markdown file."""
    try:
        with open(filepath) as f:
            content = f.read(4096)  # Only need the frontmatter
    except OSError:
        return None

    if not content.startswith("---"):
        return None

    end = content.find("\n---", 3)
    if end == -1:
        return None

    frontmatter = content[3:end].strip()
    result = {}
    for line in frontmatter.split("\n"):
        line = line.strip()
        if ":" in line:
            key, _, val = line.partition(":")
            result[key.strip()] = val.strip().strip('"').strip("'")
    return result


def discover_skills(cwd: str = "") -> list[dict]:
    """Discover user and project skills and commands (without repo-bundled skills).

    Scans:
    - User local skills: ~/.claude/skills/*/SKILL.md (or MOSS_LOCAL_SKILLS_DIR)
    - User commands: ~/.claude/commands/*.md
    - Project commands & skills: <cwd>/.claude/commands/*.md and <cwd>/.claude/skills/*/SKILL.md
    """
    skills: list[dict] = []
    seen_names: set[str] = set()

    local_skills = os.path.expanduser(os.environ.get("MOSS_LOCAL_SKILLS_DIR", "~/.claude/skills"))
    for skills_dir in (local_skills,):
        if not os.path.isdir(skills_dir):
            continue
        try:
            for name in os.listdir(skills_dir):
                if name in seen_names:
                    continue
                target = os.path.realpath(os.path.join(skills_dir, name))
                skill_file = os.path.join(target, "SKILL.md")
                if not os.path.isfile(skill_file):
                    continue
                meta = _parse_skill_frontmatter(skill_file) or {}
                seen_names.add(name)
                skills.append({
                    "name": meta.get("name", name),
                    "desc": meta.get("description", ""),
                    "type": "skill",
                    "cmd": f"/{meta.get('name', name)}",
                })
        except OSError:
            continue

    # User-scoped commands from all known HOME paths
    for home in CANDIDATE_HOMES:
        cmds_dir = os.path.join(home, ".claude", "commands")
        if not os.path.isdir(cmds_dir):
            continue
        try:
            for fname in os.listdir(cmds_dir):
                if not fname.endswith(".md"):
                    continue
                cmd_name = fname[:-3]
                if cmd_name in seen_names:
                    continue
                meta = _parse_skill_frontmatter(os.path.join(cmds_dir, fname)) or {}
                seen_names.add(cmd_name)
                skills.append({
                    "name": meta.get("name", cmd_name),
                    "desc": meta.get("description", ""),
                    "type": "command",
                    "cmd": f"/{meta.get('name', cmd_name)}",
                })
        except OSError:
            continue

    # Project-scoped commands and skills
    if cwd:
        proj_cmds = os.path.join(cwd, ".claude", "commands")
        if os.path.isdir(proj_cmds):
            try:
                for fname in os.listdir(proj_cmds):
                    if not fname.endswith(".md"):
                        continue
                    cmd_name = fname[:-3]
                    if cmd_name in seen_names:
                        continue
                    meta = _parse_skill_frontmatter(os.path.join(proj_cmds, fname)) or {}
                    seen_names.add(cmd_name)
                    skills.append({
                        "name": meta.get("name", cmd_name),
                        "desc": meta.get("description", ""),
                        "type": "command",
                        "cmd": f"/{meta.get('name', cmd_name)}",
                        "project": True,
                    })
            except OSError:
                pass

        # Project-scoped skills: <cwd>/.claude/skills/*/SKILL.md
        proj_skills = os.path.join(cwd, ".claude", "skills")
        if os.path.isdir(proj_skills):
            try:
                for name in os.listdir(proj_skills):
                    if name in seen_names:
                        continue
                    skill_file = os.path.join(proj_skills, name, "SKILL.md")
                    if not os.path.isfile(skill_file):
                        continue
                    meta = _parse_skill_frontmatter(skill_file) or {}
                    seen_names.add(name)
                    skills.append({
                        "name": meta.get("name", name),
                        "desc": meta.get("description", ""),
                        "type": "skill",
                        "cmd": f"/{meta.get('name', name)}",
                        "project": True,
                    })
            except OSError:
                pass

    return skills
