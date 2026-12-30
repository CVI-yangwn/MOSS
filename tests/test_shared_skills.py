"""Tests for ~/.moss/shared_skills symlinks, discovery, API merge, and prompt expansion."""

from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess

from moss.api import sessions as sessions_api
from moss.services import shared_skills


def test_ensure_links_and_discover_flat_nested_and_custom(tmp_path):
    # Create mock native skill dirs for claude (flat) and hermes (nested category)
    claude_src = tmp_path / "native_claude"
    (claude_src / "report").mkdir(parents=True)
    (claude_src / "report" / "SKILL.md").write_text(
        "---\nname: report\ndescription: 生成HTML报告\n---\n# Report\n",
        encoding="utf-8",
    )

    hermes_src = tmp_path / "native_hermes"
    (hermes_src / "ops" / "deploy").mkdir(parents=True)
    (hermes_src / "ops" / "deploy" / "SKILL.md").write_text(
        "---\nname: deploy\ndescription: 发布服务\n---\n# Deploy\n",
        encoding="utf-8",
    )

    shared_root = tmp_path / "shared_skills"
    # Pre-create a user-managed custom namespace dir that must not be overwritten
    (shared_root / "custom" / "my-tool").mkdir(parents=True)
    (shared_root / "custom" / "my-tool" / "SKILL.md").write_text(
        "---\nname: my-tool\ndescription: 自定义工具\n---\n",
        encoding="utf-8",
    )

    linked = shared_skills.ensure_shared_skills_links(
        str(shared_root),
        sources={
            "claude": (str(claude_src),),
            "hermes": (str(hermes_src),),
            "missing": (str(tmp_path / "does_not_exist"),),
        },
    )
    assert set(linked.keys()) == {"claude", "hermes"}
    assert os.path.islink(shared_root / "claude")
    assert os.path.islink(shared_root / "hermes")
    assert not (shared_root / "missing").exists()

    # Add a symlink cycle to verify cycle safety
    os.symlink(str(claude_src), str(claude_src / "loop"))

    items = shared_skills.discover_shared_skills(str(shared_root), ensure_links=False)
    by_cmd = {it["cmd"]: it for it in items}
    assert "/claude:report" in by_cmd
    assert "/hermes:deploy" in by_cmd
    assert "/custom:my-tool" in by_cmd

    rep = by_cmd["/claude:report"]
    assert rep["type"] == "shared_skill"
    assert rep["namespace"] == "claude"
    assert rep["skillDir"] == os.path.realpath(claude_src / "report")
    assert rep["skillFile"] == os.path.realpath(claude_src / "report" / "SKILL.md")
    assert "[claude]" in rep["desc"]


def test_merge_shared_skills_preserves_native_and_dedupes():
    native = [{"name": "report", "cmd": "/report", "desc": "native", "type": "skill"}]
    shared = [
        {"name": "claude:report", "cmd": "/claude:report", "desc": "[claude] HTML", "type": "shared_skill"},
        {"name": "report", "cmd": "/report", "desc": "dup", "type": "shared_skill"},
    ]
    merged = sessions_api._merge_shared_skills(native, shared)
    assert [m["cmd"] for m in merged] == ["/report", "/claude:report"]


def test_frontend_expand_shared_skill_prompt():
    html = pathlib.Path("moss/static/index.html").read_text(encoding="utf-8")
    m = re.search(r"(function expandSharedSkillPrompt\([\s\S]*?\n    \})", html)
    assert m, "expandSharedSkillPrompt not found in index.html"

    script = f"""
const dynamicSkills = {{
  value: [
    {{
      name: '/claude:report',
      type: 'shared_skill',
      namespace: 'claude',
      skillDir: '/home/alice/.claude/skills/report',
      skillFile: '/home/alice/.claude/skills/report/SKILL.md',
    }},
    {{ name: '/compact', type: 'command' }},
  ],
}};
{m.group(1)}
console.log(JSON.stringify({{
  withTask: expandSharedSkillPrompt('/claude:report 帮我整理今天的评测'),
  noTask: expandSharedSkillPrompt('/claude:report'),
  normalCmd: expandSharedSkillPrompt('/compact'),
  plainText: expandSharedSkillPrompt('你好'),
}}));
"""
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    out = json.loads(res.stdout.strip())
    assert out["withTask"] == (
        "请先读取并参考SKILL文档/home/alice/.claude/skills/report/SKILL.md"
        "（资源目录：/home/alice/.claude/skills/report），然后完成以下任务：\n帮我整理今天的评测"
    )
    assert out["noTask"].startswith(
        "请先读取并参考SKILL文档/home/alice/.claude/skills/report/SKILL.md"
        "（资源目录：/home/alice/.claude/skills/report）"
    )
    assert out["normalCmd"] is None
    assert out["plainText"] is None


def test_legacy_repo_skills_and_reload_removed():
    from moss import agent_secrets, session_manager as sm

    assert not any(str(p).endswith("/skills") and "moss" in str(p) for p in agent_secrets.OWNER_SKILL_SOURCES)
    discovered = {s["name"] for s in sm.discover_skills("")}
    assert "accessibility-testing" not in discovered
    assert not hasattr(sm, "_sync_codex_skills_best_effort")
    html = pathlib.Path("moss/static/index.html").read_text(encoding="utf-8")
    assert "/reload-skills" not in html
