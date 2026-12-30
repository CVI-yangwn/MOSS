#!/usr/bin/env python3
"""
Skill Flywheel — 从 MOSS session 历史中发现改进机会

扫描所有 session 的交互历史，识别以下信号：
1. 用户重复纠正 agent 同类错误 → 需要新 heuristic 规则
2. 用户手动教 agent 用某个工具 → skill 文档需要补充
3. agent 反复踩同一个坑 → 需要更新 skill 或 CLAUDE.md
4. 用户抱怨/负面反馈 → 定位改进方向

输出：改进建议列表（JSON），可直接作为 heuristic 规则或 skill 更新的 input。
"""
import json
import os
import sys
import re
import urllib.request
from collections import defaultdict
from datetime import datetime

MOSS = os.environ.get("MOSS_URL", "http://127.0.0.1:8602")

# 信号检测模式
CORRECTION_PATTERNS = [
    r"不是.*你(应该|要|得)",
    r"不要.*了",
    r"别[用做搞弄加删改装写].*了",  # "别用X了" but not "别的问题了"
    r"你(忘|漏)了",
    r"怎么又",
    r"我(说|讲)过了",
    r"你有.*skill",
    r"是不是没.*proxy",
    r"不要把.*搞",
    r"注意.*不要",
    r"记得.*通信",
    r"推了(么|没|吗)",
    r"提交了(么|没|吗)",
    r"shit了",
]

TEACHING_PATTERNS = [
    r"你(可以|能)用.*skill",
    r"我教你",
    r"这样做.*[：:]",
    r"你再指导",
    r"你(看|去看)一下.*(怎么用|怎么做|这个skill|这个工具)",  # 限定教学语境
]

FRUSTRATION_PATTERNS = [
    r"shit",
    r"有点(shit|慢|卡)",
    r"怎么(还|又|总)是",
    r"好像不(行|对)",
    r"^算了[，。\s]",  # 句首"算了"才算，排除"那算了感觉X更好"这种方向切换
]

def fetch_json(url):
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except Exception as e:
        return {"error": str(e)}

def get_sessions():
    return fetch_json(f"{MOSS}/api/sessions")

def get_history(session_id):
    data = fetch_json(f"{MOSS}/api/sessions/{session_id}/history")
    if isinstance(data, dict):
        return data.get("messages", [])
    return []

def extract_user_messages(messages):
    result = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get("role") != "user":
            continue
        content = str(m.get("content", ""))
        if content.startswith("<local-command"):
            continue
        if "context. The summary below" in content:
            continue
        result.append({
            "text": content[:500],
            "timestamp": m.get("timestamp", ""),
        })
    return result

def match_patterns(text, patterns):
    matched = []
    for p in patterns:
        if re.search(p, text, re.IGNORECASE):
            matched.append(p)
    return matched

def analyze_session(session_info):
    sid = session_info["sessionId"]
    name = session_info.get("cwdShort", sid[:8])
    msgs = get_history(sid)
    user_msgs = extract_user_messages(msgs)

    findings = []
    for msg in user_msgs:
        text = msg["text"]
        ts = msg["timestamp"]

        corrections = match_patterns(text, CORRECTION_PATTERNS)
        if corrections:
            findings.append({
                "type": "correction",
                "session": name,
                "timestamp": ts,
                "text": text[:200],
                "patterns": corrections,
            })

        teachings = match_patterns(text, TEACHING_PATTERNS)
        if teachings:
            findings.append({
                "type": "teaching",
                "session": name,
                "timestamp": ts,
                "text": text[:200],
                "patterns": teachings,
            })

        frustrations = match_patterns(text, FRUSTRATION_PATTERNS)
        if frustrations:
            findings.append({
                "type": "frustration",
                "session": name,
                "timestamp": ts,
                "text": text[:200],
                "patterns": frustrations,
            })

    return findings

def synthesize(all_findings):
    """Group findings by theme and produce actionable suggestions."""
    by_type = defaultdict(list)
    for f in all_findings:
        by_type[f["type"]].append(f)

    suggestions = []

    # Repeated corrections → heuristic rule candidates
    if by_type["correction"]:
        texts = [f["text"] for f in by_type["correction"]]
        suggestions.append({
            "priority": "high",
            "category": "heuristic_rule",
            "summary": f"用户在 {len(by_type['correction'])} 处纠正了 agent 行为",
            "evidence": texts[:5],
            "action": "分析纠正模式，生成对应的 heuristic 规则写入 rules.jsonl",
        })

    # Teaching moments → skill doc gaps
    if by_type["teaching"]:
        texts = [f["text"] for f in by_type["teaching"]]
        sessions = list(set(f["session"] for f in by_type["teaching"]))
        suggestions.append({
            "priority": "medium",
            "category": "skill_doc_update",
            "summary": f"用户在 {sessions} 中手动教 agent 使用工具/方法",
            "evidence": texts[:5],
            "action": "检查相关 skill 文档是否缺失关键信息，补充到 SKILL.md 或 CLAUDE.md",
        })

    # Frustration → UX issues
    if by_type["frustration"]:
        texts = [f["text"] for f in by_type["frustration"]]
        suggestions.append({
            "priority": "medium",
            "category": "ux_improvement",
            "summary": f"用户在 {len(by_type['frustration'])} 处表达不满",
            "evidence": texts[:5],
            "action": "定位不满根因，改进对应 skill 或 agent 行为规则",
        })

    return suggestions

def main():
    sessions = get_sessions()
    if isinstance(sessions, dict) and "error" in sessions:
        print(json.dumps({"error": f"MOSS unreachable: {sessions['error']}"}))
        sys.exit(1)

    all_findings = []
    for s in sessions:
        findings = analyze_session(s)
        all_findings.extend(findings)

    suggestions = synthesize(all_findings)

    report = {
        "scan_time": datetime.utcnow().isoformat(),
        "sessions_scanned": len(sessions),
        "total_findings": len(all_findings),
        "findings_by_type": {
            "corrections": len([f for f in all_findings if f["type"] == "correction"]),
            "teachings": len([f for f in all_findings if f["type"] == "teaching"]),
            "frustrations": len([f for f in all_findings if f["type"] == "frustration"]),
        },
        "suggestions": suggestions,
        "raw_findings": all_findings,
    }

    print(json.dumps(report, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
