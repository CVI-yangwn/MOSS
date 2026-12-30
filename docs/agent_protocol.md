# Task Board Agent Protocol

MOSS 提供 Task Board 用于跨 session/agent 任务协作。所有 Claude Code session 和 Codex 都应参与。

## 端口发现

```bash
# 获取 MOSS_URL（所有涉及 MOSS 的操作前先执行）
MOSS_URL=$(bash scripts/moss_port.sh)
```

## 角色分工

- **Claude Code (Opus) session**：擅长 plan、review、可视化、架构设计
- **Codex**：擅长写代码、写测试、重构、批量迁移

原则：**自己做 plan/review，把 coding 实现甩给 Codex**。

## 启动时自动检查

Session 启动后，主动检查有没有分配给你的任务：

```bash
curl -s ${MOSS_URL}/api/tasks/poll | python3 -c "
import sys,json
tasks=json.load(sys.stdin)
if tasks:
    print(f'[task-board] {len(tasks)} 个任务等待认领')
    for t in tasks[:3]:
        print(f'  {t[\"id\"][:8]} | {t[\"title\"]} | type={t[\"assignee_type\"]}')
"
```

如果有适合你的任务（`assignee_type` 匹配 `claude-code` 或 `any`），且当前用户没有给你其他指令，可以主动认领并执行。

## 如何认领和完成任务

```bash
# 认领
curl -s -X POST ${MOSS_URL}/api/tasks/<TASK_ID>/claim \
  -H "Content-Type: application/json" -d '{"session_id":"<你的 session_id>"}'

# 执行完成后提交结果
curl -s -X POST ${MOSS_URL}/api/tasks/<TASK_ID>/complete \
  -H "Content-Type: application/json" \
  -d '{"result":"<你的工作成果>","artifacts":["<修改的文件路径>"]}'

# 如果做不了，释放回去
curl -s -X POST ${MOSS_URL}/api/tasks/<TASK_ID>/release
```

## 如何发布任务

当你的工作中有适合其他 agent 做的部分：

```bash
# 发布给 Codex 做（代码实现类）
curl -s -X POST ${MOSS_URL}/api/tasks \
  -H "Content-Type: application/json" \
  -d '{"title":"简短标题","spec":"详细的 prompt，要写清楚做什么、在哪里做、验收标准","creator":"<你的 session_id>","assignee_type":"codex","metadata":{"cwd":"<工作目录>"}}'

# 然后提交给 Codex 执行
curl -s -X POST ${MOSS_URL}/api/tasks/<TASK_ID>/submit-codex
```

## Workflow 模板

批量任务用 workflow 编排：

```bash
# Fan-out: 并行执行同类任务
curl -s -X POST ${MOSS_URL}/api/workflows -H "Content-Type: application/json" \
  -d '{"template":"fan-out","creator":"<session>","inputs":[{"title":"...","spec":"..."},...],"steps":[{"assignee_type":"codex"}]}'

# Pipeline: 串行流水线（前一步输出给后一步）
curl -s -X POST ${MOSS_URL}/api/workflows -H "Content-Type: application/json" \
  -d '{"template":"pipeline","creator":"<session>","steps":[{"title":"Design","spec":"...","assignee_type":"claude-code"},{"title":"Implement","spec":"...","assignee_type":"codex"}]}'

# Pair-review: 两个独立 review + 仲裁
curl -s -X POST ${MOSS_URL}/api/workflows -H "Content-Type: application/json" \
  -d '{"template":"pair-review","creator":"<session>","inputs":[{"diff":"..."}]}'

# 查看进度
curl -s ${MOSS_URL}/api/workflows/<WF_ID>/progress
```

## 规则

- 不要认领 `assignee_type=codex` 的任务（那是给 Codex 的）
- 不要把 plan/review/决策类任务发给 Codex（它不擅长）
- 发布任务时 spec 必须写清楚（Codex 无法反问，必须一次说明白）
- 完成任务后及时 complete，让下游依赖解锁
