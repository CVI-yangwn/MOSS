# MOSS 设计方案：跨 Harness 协作编排（Cross-Harness Orchestration）

## 1. 背景与目标

MOSS（MOSS）已经具备 `AgentBridgeRegistry`（统一接入 `agy`、`hermes`、`codex`、`claude`、`dell-pi`）、`event_bus`（`session.completed` / `session.waiting`）、`collab_rooms` 和 `mcp_server` 等基础设施，但目前各个 harness 会话仍是**彼此孤立**的，需要人手工在不同窗口之间复制粘贴上下文。

参考开源项目 **[BytePioneer-AI/codex-host](https://github.com/BytePioneer-AI/codex-host)** 的多 Agent 协作理念，MOSS 的目标是从“多会话管理工具”升级为**跨 Harness 协作编排引擎**，支持不同强项的 harness 自动配合工作——例如：
- **`agy` 负责写代码（Builder） + `codex` 负责独立审查与监督（Reviewer/Supervisor）**
- **`claude` 负责架构设计与拆解 + `agy`/`codex` 并行实现 + `codex` 跑测试审计**
- **在任意主会话中通过 `#codex` / `#claude` / `#agy` 一键委派子任务并自动回传结论**

---

## 2. 对 `BytePioneer-AI/codex-host` 的借鉴与取舍

| `codex-host` 设计原语 | 核心价值 | MOSS 中的落地方式 |
| --- | --- | --- |
| **Composer `#` 跨 Harness 委派 + Auto Report-Back** | 在主会话输入 `#codex 审查当前 diff`，后台拉起/复用原生子会话，完成后自动把结论回传主线程 | 复用 `AgentBridgeRegistry` + `event_bus`（`session.completed`），支持一键委派与自动回灌 |
| **Independent Review Workflow** | 让不同模型/harness 对同一份代码改动做独立 Diff Audit，减少单模型盲区 | 一等公民 **Supervisor Loop（Builder + Reviewer 监督闭环）**，基于 `git diff` 证据驱动，支持结构化裁决 |
| **Multi-Agent Group Chat（`@mention` 接力）** | 多角色在共享工作区房间里通过 `@mention` 接力讨论与分工 | 在现有 `collab_rooms.py` / `api/collab.py` 基础上扩展角色（`role`）、自动接力规则与回合护栏 |
| **Cross-Harness Handoff** | 会话中途无损交接上下文到另一个 harness | 复用 MOSS 现有 `harness_converter.py` + `shared_memory.py`，扩展支持 `agy` |
| **Local-First + Native Isolation** | 保留每个 harness 原生能力、本地凭据与 worktree 隔离 | 沿用 MOSS 现有 owner-scoped `agent_homes` + tmux/headless 托管，不引入外部中心服务 |

---

## 3. 核心架构设计

```text
Web UI (#委派 / 监督面板 / 协作室)  /  MCP Tools (Agent 自主委派)
                          |
              POST /api/orchestrator/*
                          |
        +-----------------+-----------------+
        |       Orchestration Engine        |
        |  (moss/services/orchestrator.py)
        |  - DelegationManager (#委派)       |
        |  - ReviewLoopRunner (Builder+Rev) |
        |  - RoomRelayEngine (@mention接力)  |
        |  - Guardrails (轮次/超时/人工接管)  |
        +--------+-----------------+--------+
                 |                 |
         event_bus 订阅      Context / Diff 打包
   (session.completed /     (git diff + 变更摘要 +
    session.waiting)         最近 N 条回复)
                 |                 |
        +--------v-----------------v--------+
        |       AgentBridgeRegistry         |
        |  agy  |  codex  |  claude  |  pi  |
        +-----------------------------------+
```

### 3.1 核心实体与持久化

数据持久化到 `persist/orchestrator.sqlite3`（WAL 模式，独立于在线 session 列表热路径，不拖慢主界面）：

1. **`Delegation`（单次跨 Harness 委派）**
   - `delegation_id`, `owner_user_id`, `parent_session_id`, `parent_harness`
   - `child_session_id`, `child_harness`, `cwd`
   - `task_prompt`, `context_mode`（`none` / `git_diff` / `recent_messages` / `both`）
   - `status`: `queued` → `running` → `waiting_approval` → `completed` | `failed` | `cancelled`
   - `auto_report_back`: `bool`（完成后自动把结果摘要回灌给 `parent_session_id`）
   - `result_summary`, `created_at`, `completed_at`

2. **`SupervisionLoop`（监督/审查闭环，如 `agy` 写 + `codex` 审）**
   - `loop_id`, `owner_user_id`, `cwd`, `name`
   - `builder`: `{harness: "agy", session_id, role_prompt}`
   - `reviewer`: `{harness: "codex", session_id, role_prompt, readonly: true}`
   - `policy`:
     - `trigger`: `on_builder_complete`（自动）或 `manual`（手动点“送审”）
     - `max_rounds`: 默认 `3`（防无限扯皮）
     - `require_diff`: 默认 `true`（工作区无实际 `git diff` 时不浪费 reviewer token）
     - `auto_fix_on_reject`: 默认 `true`（`REQUEST_CHANGES` 自动回灌给 builder 修改；也可设为 `false` 先让人看）
     - `pause_on_waiting`: 默认 `true`（任一方卡审批时暂停循环并弹通知）
   - `state`: `idle` | `building` | `reviewing` | `awaiting_human` | `approved` | `stopped`
   - `current_round`, `rounds[]`（记录每轮的 `diff_stat`、`builder_summary`、`verdict`、`review_comments`）

---

## 4. 关键机制设计

### 4.1 监督闭环状态机（以 `agy` 写代码 + `codex` 监督为例）

```mermaid
stateDiagram-v2
    [*] --> Building: 用户给 Builder(agy) 下达任务
    Building --> DiffCheck: 收到 agy 的 session.completed
    DiffCheck --> Idle: 无代码改动(git diff 为空)
    DiffCheck --> Reviewing: 打包 git diff + 目标摘要 发给 Reviewer(codex)
    Reviewing --> VerdictParse: 收到 codex 的 session.completed
    VerdictParse --> Approved: verdict == APPROVE
    VerdictParse --> AwaitingHuman: 达到 max_rounds 或解析不确定
    VerdictParse --> Building: verdict == REQUEST_CHANGES 且 round < max_rounds (回灌问题清单给 agy)
    Approved --> [*]: 桌面通知用户「审查通过」
    AwaitingHuman --> [*]: 桌面通知用户介入决策
```

### 4.2 Reviewer 结构化裁决协议（确定性解析，不靠猜）

派发给 `reviewer`（如 `codex`）的 Prompt 模板强制附带：
1. **任务目标**（用户原始需求 + `builder` 本轮最终回复摘要）
2. **变更证据**（`git status --short` + 截断保护后的 `git diff` + 可选测试结果）
3. **只读约束**（明确告知 Reviewer 仅做代码审查与风险定位，不要直接改写工作区文件，避免和 Builder 写冲突）
4. **结构化输出块**（要求在回复末尾输出固定标记块）：
   ```text
   <MOSS_REVIEW_VERDICT>
   VERDICT: APPROVE | REQUEST_CHANGES
   BLOCKERS:
   - [file:line] 具体问题与复现/修复建议
   WARNINGS:
   - 可选改进建议
   </MOSS_REVIEW_VERDICT>
   ```
- 解析器优先提取 `<MOSS_REVIEW_VERDICT>`；若 Reviewer 未按格式输出，**不盲目猜测**，而是切入 `awaiting_human` 交由用户一键选择「放行 / 发回修改」。

### 4.3 防死循环与安全护栏

1. **最大轮次上限**：默认 `max_rounds = 3`，超限自动停在 `awaiting_human` 并通知用户。
2. **Diff 指纹去重**：记录每轮 `sha256(git diff)`；若 Builder 修改后 diff 与上一轮完全一致（原地打转），立即熔断暂停并提醒用户。
3. **写冲突防护**：
   - Reviewer 默认以只读审查 Prompt 运行（不编辑文件）；
   - 如需并行多 Builder 写代码，强制要求分别绑定不同 `git worktree` 路径。
4. **随时一键接管 / 急停**：任意时刻可点击 `Pause` / `Stop`，立即中止自动派发并保留双方完整会话历史。
5. **权限隔离**：所有编排操作均校验 `can_write_session(builder, user)` 与 `can_write_session(reviewer, user)`，不越权操作他人会话。

---

## 5. 接口与交互设计

### 5.1 REST API（`moss/api/orchestrator.py`）
- `POST /api/orchestrator/delegate`：发起一次跨 Harness 委派（可选复用已有 session 或自动新建）
- `GET /api/orchestrator/delegations?parentSessionId=...`：查询委派列表与状态
- `POST /api/orchestrator/delegations/{id}/cancel`：取消委派
- `POST /api/orchestrator/loops`：创建/绑定监督闭环（选择 Builder session + Reviewer session/harness + policy）
- `GET /api/orchestrator/loops` / `GET /api/orchestrator/loops/{loop_id}`：查看闭环状态与每轮 Review 记录
- `POST /api/orchestrator/loops/{loop_id}/trigger-review`：手动触发一次审查
- `POST /api/orchestrator/loops/{loop_id}/action`：`pause` / `resume` / `approve` / `send_back` / `stop`

### 5.2 MCP Tools（`moss/mcp_server.py`）
让 Agent 自身也能主动拉其他 harness 协同：
- `moss_delegate(target_harness, prompt, cwd, context_mode="git_diff", wait=False)`
- `moss_delegation_status(delegation_id)`
- `moss_request_review(reviewer_harness="codex", cwd=..., goal=...)`

### 5.3 Web UI 交互（`moss/static/index.html`）
1. **Composer `#` 快捷委派**（借鉴 `codex-host`）：
   - 在输入框敲 `#` 弹出可用 harness / 已有会话下拉（`#codex`、`#claude`、`#agy`、`#dell-pi`）；
   - 发送后在主对话流中插入一张**委派状态卡片**（显示子会话实时状态 `running / waiting / done`、点击可跳转到子会话，完成后自动折叠展示回传摘要）。
2. **顶栏「监督闭环」按钮 & 抽屉面板**：
   - 在任意会话（如 `agy`）顶栏一键开启「由 Codex 监督」，展示当前轮次（`Round 1/3 · Reviewing`）、每轮 Diff 与裁决记录，并提供「手动送审 / 暂停 / 人工放行 / 发回修复」按钮。
3. **通知联动**：
   - 复用刚修好的 `event_bus` + `/api/alerts`，在 `Approved`、`AwaitingHuman`、`Delegation Completed` 时推送桌面通知。

---

## 6. 分阶段实施路线（在 `moss` worktree 推进）

- **Phase 1（MVP — 核心闭环，优先可感可用）**
  1. 新建 `moss/services/orchestrator.py`（SQLite 存储 + `event_bus` 订阅器 + `git diff` 打包器 + `<MOSS_REVIEW_VERDICT>` 解析器）。
  2. 实现 `Delegation`（单次跨 harness 委派 + 自动回传）和 `SupervisionLoop`（`agy` 写 + `codex` 审闭环）。
  3. 新增 `moss/api/orchestrator.py` 并挂载到 `app.py`。
  4. 补齐 `tests/test_orchestrator.py`（覆盖状态机流转、APPROVE/REQUEST_CHANGES、max_rounds 熔断、diff 指纹去重、权限校验）。
- **Phase 2（前端 UI + MCP 暴露）**
  1. 前端接入 Composer `#` 委派下拉与对话内委派卡片。
  2. 前端顶栏接入「监督闭环」配置/状态抽屉。
  3. `mcp_server.py` 暴露 `moss_delegate` / `moss_request_review`。
- **Phase 3（协作室演进与跨 Harness Handoff）**
  1. 升级 `collab_rooms.py` 支持成员 `role` 与 `@mention` 自动接力。
  2. 扩展 `harness_converter.py` 支持 `agy` 的上下文交接。
