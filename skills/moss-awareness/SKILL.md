---
name: moss-awareness
description: "Multi-session awareness via MOSS. Enables discovering peer sessions, sending messages, checking status, and proactive cross-session collaboration. This skill should be loaded at session start — it defines WHEN and HOW to communicate with other agents, not just the API."
user-invocable: false
---

# MOSS Awareness — 多 Session 协作感知

你不是独立工作的。本机或多节点 fleet 里运行着多个异构 agent session（Claude Code、Codex、Grok、Gemini/OpenCode 等），通过 MOSS 互相感知和通信。

MOSS 是 meta 通信层：它不等同于某个 harness，也不把 worker 定义为单个 session。worker 是节点级 MOSS daemon，session 是 worker 管理的资源，harness 差异由 Agent Bridge adapter 屏蔽。

## 核心原则

**你有同事。** 遇到问题时先看看有没有人能帮忙，做完事情如果影响到别人就主动通知。

## 先确认「我是谁」

MOSS session 的最终 native UUID 可能在进程启动后才出现。不要用 cwd、标题或 tmux 名猜自己的 ID。

- 有 `moss` MCP 时，先调用 `moss_whoami`。它返回 `localSessionId`、`globalSessionId`、harness、owner 和当前 sidebar group。
- 没有 MCP 时，用当前 native session ID 查询：

```bash
curl -s "${MOSS_URL:-http://127.0.0.1:8602}/api/agent/sessions/<SESSION_ID>/context?harness=<HARNESS>" \
  "${MOSS_AUTH_HEADERS[@]}" | python3 -m json.tool
```

这里的 `groups` 是用户在 MOSS sidebar 创建的项目分组；它不同于 collaboration room / agent room。Group 会动态变化，执行跨 session 操作前重新查询，不要依赖启动时环境变量。

---

## API Quick Reference

Base URL: 默认 `http://127.0.0.1:8602`；如果当前环境指定了 dev/controller 地址，优先使用用户给出的地址。

Owner 隔离已启用。所有 REST curl 都应带当前 session owner 头，避免被 MOSS 当成 `shared` 用户而 403：

```bash
MOSS_AUTH_HEADERS=()
if [ -n "${CC_OWNER_USER_ID:-}" ] && [ -n "${CC_OWNER_USERNAME:-}" ]; then
  MOSS_AUTH_HEADERS=(-H "X-MOSS-User-Id: ${CC_OWNER_USER_ID}" -H "X-MOSS-Username: ${CC_OWNER_USERNAME}")
fi
```

### 实时事件流（优先于轮询）

全局事件 WS：

```bash
python3 - <<'PY'
import asyncio, json, websockets

async def main():
    async with websockets.connect("ws://127.0.0.1:8602/ws/fleet/events?user=shared&since=0") as ws:
        while True:
            event = json.loads(await ws.recv())
            print(json.dumps(event, ensure_ascii=False))

asyncio.run(main())
PY
```

事件是 harness-agnostic 的，常见字段：

```json
{
  "type": "session.completed",
  "globalSessionId": "node-a:grok:tmux:demo",
  "sessionId": "tmux:demo",
  "harness": "grok",
  "fleetNodeId": "node-a",
  "ownerUserId": "user:alice"
}
```

REST fallback：

```bash
curl -s "http://127.0.0.1:8602/api/fleet/events?since=0&limit=50" | python3 -m json.tool
```

### 协作房间（多 session 项目视图）

当一个任务需要多个异构 agent 协作时，优先建立 collaboration room，而不是只靠某个 session 的 WS。
room snapshot 通过 HTTP 聚合每个成员最近历史和状态，适合手机端、断连恢复和分享团队进度。

```bash
curl -s -X POST "http://127.0.0.1:8602/api/collab/rooms" \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"name":"rio collect"}'

curl -s -X POST "http://127.0.0.1:8602/api/collab/rooms/<ROOM_ID>/members" \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"key":"local:codex:tmux:rio","sessionId":"tmux:rio","harness":"codex","title":"rio"}'

curl -s "http://127.0.0.1:8602/api/collab/rooms/<ROOM_ID>/snapshot?limit=20" \
  "${MOSS_AUTH_HEADERS[@]}" | python3 -m json.tool
```

### 查看所有在线 agent session

优先使用通用 Agent Bridge/fleet API：

```bash
curl -s "http://127.0.0.1:8602/api/agent/sessions" | python3 -m json.tool
curl -s "http://127.0.0.1:8602/api/fleet/sessions" | python3 -m json.tool
```

兼容旧 Claude-only API：

```bash
curl -s http://127.0.0.1:8602/api/sessions | python3 -c "
import sys, json
for s in json.load(sys.stdin):
    status = 'working' if not s.get('waiting', True) else 'idle'
    print(f\"  {s['cwdShort']:20s} | {s['sessionId'][:8]} | msgs={s.get('messageCount',0):3d} | {s.get('lastUserMessage','')[:40]}\")
"
```

### 给某个 session 发消息

如果有 `globalSessionId`，优先走 fleet 路由：

```bash
curl -s -X POST "http://127.0.0.1:8602/api/fleet/sessions/<GLOBAL_SESSION_ID>/send" \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"message":"[来自 <你的项目名>] 消息内容"}'
```

本机通用 agent API：

```bash
curl -s -X POST "http://127.0.0.1:8602/api/agent/sessions/<SESSION_ID>/send" \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"message":"[来自 <你的项目名>] 消息内容"}'
```

兼容旧 Claude-only API：

```bash
curl -s -X POST "http://127.0.0.1:8602/api/sessions/<SESSION_ID>/send" \
  "${MOSS_AUTH_HEADERS[@]}" \
  -H "Content-Type: application/json" \
  -d '{"message":"[来自 <你的项目名>] 消息内容"}'
```

**消息格式规范**：始终以 `[来自 <你的cwdShort>]` 开头，让接收方知道来源。

### 检查某个 session 是否空闲

```bash
curl -s "http://127.0.0.1:8602/api/sessions/<SESSION_ID>/waiting"
# {"waiting": true} = 空闲等待用户输入
# {"waiting": false} = 正在工作
```

### 查看全局共享 skills

```bash
curl -s http://127.0.0.1:8602/api/skills | python3 -c "
import sys, json
skills = json.load(sys.stdin)
print(f'{len(skills)} skills available')
for s in skills[:10]:
    print(f\"  {s['name']:25s} | {s.get('description','')[:60]}\")
"
```

### 查看消息队列

```bash
curl -s http://127.0.0.1:8602/api/queue
```

---

## 何时主动通信（行为规则）

### 必须通知的场景

| 场景 | 动作 |
|------|------|
| 修复了共享基础设施 | 通知所有可能受影响的 session（如 webbridge、proxy、MOSS event stream、服务恢复） |
| 修改了共享 skill | 通知使用该 skill 的 session reload：`POST /api/sessions/{id}/reload-skills` |
| 发现其他 session 的任务相关的信息 | 主动发送 |
| 完成了别人请求的工作 | 回复结果 |
| 即将执行影响全局的操作 | 先通知再执行（如重启 supervisord、修改 Chrome profile） |

### 应该查询的场景

| 场景 | 动作 |
|------|------|
| 遇到一个问题，不确定别人是否遇到过 | 先 list sessions，看有没有相关项目 |
| 需要某个领域的经验 | 看看对应 session 是否在线，发消息问 |
| 用户提到另一个项目的事情 | 通过 MOSS 查那个 session 的状态 |

### 不要做的事

- 不要频繁 poll 其他 session 的状态；需要感知完成/回复时优先订阅 `/ws/fleet/events`
- 不要给正在工作的 session 发无关消息（先 check waiting）
- 不要假设其他 session 看到了你的消息就一定会回复（它可能在忙）
- 消息不要太长 — 对方的 context window 也有限

---

## Session 发现模式

启动时或需要协作时，先了解环境：

```bash
# 一行命令看全貌
curl -s http://127.0.0.1:8602/api/sessions | python3 -c "
import sys, json
sessions = json.load(sys.stdin)
print(f'=== {len(sessions)} sessions online ===')
for s in sessions:
    alive = 'alive' if s.get('alive') else 'DEAD'
    print(f\"  {s['cwdShort']:20s} | {alive} | {s.get('messageCount',0):3d} msgs | last: {s.get('lastUserMessage','')[:50]}\")
"
```

常见的 session 角色：

| cwdShort | 职责 |
|----------|------|
| moss | MOSS 自身开发、文档编写 |
| backend | 后端服务开发与测试 |
| frontend | Web 前端与交互优化 |
| workspace | 通用工作目录 |

---

## 收到来自其他 session 的消息时

消息以 `[来自 XXX]` 开头的都是跨 session 通信。处理原则：

1. **信息通知类**（"已修复..."、"已恢复..."）→ 记下，继续当前工作
2. **请求帮助类**（"你能帮我看看..."）→ 如果当前不忙且相关，回复
3. **状态查询类**（"你的 XX 什么情况"）→ 简要回复当前状态
4. **指导类**（"你可以这样做..."）→ 按建议尝试

---

## MOSS 不可用时

如果 `curl http://127.0.0.1:8602/api/sessions` 失败：
- MOSS 可能没启动
- 不影响你本地工作，只是无法跨 session 通信
- 不需要主动修复（除非用户要求）

---

## 完整示例：发现问题 → 查找帮助 → 通知修复

```bash
# 1. 遇到 webbridge 问题，看看谁管基础设施
curl -s http://127.0.0.1:8602/api/sessions | python3 -c "
import sys, json
for s in json.load(sys.stdin):
    if 'TriMinistry' in s['cwdShort']:
        print(f\"Infrastructure session: {s['sessionId']}\")
"

# 2. 发消息请求帮助
curl -s -X POST "http://127.0.0.1:8602/api/sessions/<tmos_session_id>/send" \
  -H "Content-Type: application/json" \
  -d '{"message":"[来自 text_cluster] webbridge extension_connected=false，我这边需要用浏览器验证页面渲染，能帮看看吗？"}'

# 3. 问题修复后通知相关方
curl -s -X POST "http://127.0.0.1:8602/api/sessions/<other_id>/send" \
  -H "Content-Type: application/json" \
  -d '{"message":"[来自 text_cluster] 刚才的渲染问题已解决，是 flexbuilder 代码里少了一个 import。"}'
```
