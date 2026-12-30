"""Review verdict parsing and the review/handoff/challenge/delegation prompts."""

from __future__ import annotations

from typing import Any

from .store import _VERDICT_BLOCK_RE, _VERDICT_LINE_RE


def parse_review_verdict(text: str) -> dict[str, Any]:
    """Deterministically parse reviewer output into APPROVE / REQUEST_CHANGES / UNCERTAIN."""
    raw = str(text or "").strip()
    if not raw:
        return {"verdict": "UNCERTAIN", "blockers": [], "warnings": [], "raw": ""}
    block_match = _VERDICT_BLOCK_RE.search(raw)
    scope = block_match.group(1) if block_match else raw
    verdict_match = _VERDICT_LINE_RE.search(scope)
    if not verdict_match:
        return {"verdict": "UNCERTAIN", "blockers": [], "warnings": [], "raw": raw[:2000]}
    verdict = verdict_match.group(1).upper()
    blockers: list[str] = []
    warnings: list[str] = []
    section = ""
    for line in scope.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper.startswith("BLOCKERS:"):
            section = "blockers"
            rest = stripped.split(":", 1)[1].strip()
            if rest and rest.lower() not in {"none", "无", "-"}:
                blockers.append(rest.lstrip("-•* ").strip())
            continue
        if upper.startswith("WARNINGS:"):
            section = "warnings"
            rest = stripped.split(":", 1)[1].strip()
            if rest and rest.lower() not in {"none", "无", "-"}:
                warnings.append(rest.lstrip("-•* ").strip())
            continue
        if upper.startswith("VERDICT:"):
            continue
        item = stripped.lstrip("-•* ").strip()
        if not item or item.lower() in {"none", "无"}:
            continue
        if section == "blockers":
            blockers.append(item)
        elif section == "warnings":
            warnings.append(item)
    return {
        "verdict": verdict,
        "blockers": blockers,
        "warnings": warnings,
        "raw": raw[:4000],
    }


def build_review_prompt(
    *,
    loop_name: str,
    round_num: int,
    max_rounds: int,
    builder_harness: str,
    builder_reply: str,
    git_ctx: dict[str, Any],
    instructions: str = "",
    cwd: str = "",
    user_prompt: str = "",
) -> str:
    sections = [
        f"[MOSS Supervision Review · {loop_name or 'workspace'} · Round {round_num}/{max_rounds}]",
        f"你现在担任独立代码审查者（只读模式，**不要修改任何工作区文件**）。"
        f"Builder（`{builder_harness}`）刚刚完成了一轮任务，请你对照「用户原始需求」与实际代码改动，审查是否完整满足需求、有无遗漏、边界条件、潜在 Bug 与回归风险。",
    ]
    if (instructions or "").strip():
        sections.append(f"## 用户监督指令（最高优先级）\n{instructions.strip()}")
    if (user_prompt or "").strip():
        sections.append(f"## 用户对上游的原始需求输入\n{user_prompt.strip()[:2000]}")
    if builder_reply:
        sections.append(f"## 上游修改意图与说明（{builder_harness}）\n{builder_reply[:3000]}")
    loc_lines = []
    if (cwd or "").strip():
        loc_lines.append(f"- 工作目录：`{cwd.strip()}`")
    if git_ctx.get("headSha"):
        loc_lines.append(f"- 当前 HEAD：`{git_ctx.get('commitStatus') or git_ctx['headSha']}`")
    if git_ctx.get("status"):
        loc_lines.append(f"- 变更文件清单：\n```\n{git_ctx['status'][:2000]}\n```")
    loc_lines.append("请自行在上述工作目录中通过 `git diff` / `git show HEAD` 或直接读取变更文件核对完整改动与上下文。")
    sections.append("## 代码定位线索\n" + "\n".join(loc_lines))
    sections.append(
        "## 输出要求\n"
        "请给出简洁、有代码依据的审查意见，并在回复末尾严格附加以下标记块：\n"
        "<MOSS_REVIEW_VERDICT>\n"
        "VERDICT: APPROVE 或 REQUEST_CHANGES\n"
        "BLOCKERS:\n"
        "- [file:line] 具体问题描述与修复建议（若无则写 None）\n"
        "WARNINGS:\n"
        "- 可选优化建议（若无则写 None）\n"
        "</MOSS_REVIEW_VERDICT>"
    )
    return "\n\n".join(sections)


def build_handoff_prompt(
    *,
    loop_name: str,
    round_num: int,
    upstream_harness: str,
    upstream_reply: str,
    git_ctx: dict[str, Any],
    instructions: str = "",
    cwd: str = "",
    user_prompt: str = "",
) -> str:
    sections = [
        f"[MOSS Pipeline Handoff · {loop_name or 'workspace'} · Step #{round_num}]",
        f"上游窗口（`{upstream_harness}`）已完成当前阶段任务，现在由你接力继续执行下一阶段工作。",
    ]
    if (instructions or "").strip():
        sections.append(f"## 你的阶段任务指令\n{instructions.strip()}")
    if (user_prompt or "").strip():
        sections.append(f"## 用户对上游的原始需求输入\n{user_prompt.strip()[:2000]}")
    if upstream_reply:
        sections.append(f"## 上游修改意图与产出摘要（{upstream_harness}）\n{upstream_reply[:3500]}")
    loc_lines = []
    if (cwd or "").strip():
        loc_lines.append(f"- 工作目录：`{cwd.strip()}`")
    if git_ctx.get("headSha"):
        loc_lines.append(f"- 当前 HEAD：`{git_ctx.get('commitStatus') or git_ctx['headSha']}`")
    if git_ctx.get("status"):
        loc_lines.append(f"- 相关变更文件：\n```\n{git_ctx['status'][:2000]}\n```")
    if loc_lines:
        loc_lines.append("如需查看具体代码细节，请自行在上述目录中读取对应文件或运行 `git diff` / `git show`。")
        sections.append("## 代码定位线索\n" + "\n".join(loc_lines))
    return "\n\n".join(sections)


def build_challenge_prompt(
    *,
    reviewer_harness: str,
    round_num: int,
    parsed_verdict: dict[str, Any],
    extra_feedback: str = "",
) -> str:
    lines = [f"[MOSS {reviewer_harness} 审查质疑 · Round {round_num}]"]
    lines.append(f"`{reviewer_harness}` 审查了你上一轮的改动，认为存在以下问题需要核实或修复：")
    blockers = parsed_verdict.get("blockers") or []
    warnings = parsed_verdict.get("warnings") or []
    if blockers:
        lines.append("\n### 必须处理的问题（Blockers）")
        for item in blockers:
            lines.append(f"- {item}")
    if warnings:
        lines.append("\n### 建议关注（Warnings）")
        for item in warnings:
            lines.append(f"- {item}")
    if not blockers and parsed_verdict.get("raw"):
        lines.append("\n### 审查原文\n" + str(parsed_verdict["raw"])[:2500])
    if extra_feedback.strip():
        lines.append("\n### 用户补充意见\n" + extra_feedback.strip())
    lines.append("\n请逐项核实：确认属实的直接修复并跑相关测试；若认为审查有误，请给出代码与运行证据说明原因。")
    return "\n".join(lines)


def build_delegation_prompt(
    *,
    parent_harness: str,
    task_prompt: str,
    context_mode: str,
    parent_reply: str,
    git_ctx: dict[str, str],
) -> str:
    parts = [f"[MOSS Delegation from {parent_harness}]", task_prompt.strip()]
    if context_mode in {"recent_messages", "both"} and parent_reply:
        parts.append(f"## 主会话最近回复\n{parent_reply[:2500]}")
    if context_mode in {"git_diff", "both"} and git_ctx.get("hasChanges"):
        if git_ctx.get("status"):
            parts.append(f"## Git Status\n```\n{git_ctx['status'][:1500]}\n```")
        if git_ctx.get("diff"):
            parts.append(f"## Git Diff\n```diff\n{git_ctx['diff']}\n```")
    return "\n\n".join(parts)
