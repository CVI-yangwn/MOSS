# MOSS 架构亮点与当前工程边界

这份文档记录 MOSS（MOSS）的技术定位、关键设计和当前运行策略。它和产品介绍不同，重点说明每项技术解决了什么问题，以及哪些能力目前不应该默认打开。

## 一句话定位

MOSS 不是某一个 Coding Agent 的 UI，而是一个面向异构 harness 的 session control plane：把 Claude、Codex、Dell-Pi 等终端进程统一抽象成可发现、可发送、可查询、可中断、可销毁的 session，并通过 Web、REST、WebSocket、MCP 和多节点 Worker API 对外提供能力。

```text
外部 Agent / Web / 手机 / MCP Client
                 |
          REST + WebSocket + MCP
                 |
          MOSS Agent Bridge
                 |
       tmux + Claude/Codex/Dell-Pi
                 |
       本机 Worker / 多节点 Fleet
```

## 技术亮点

| 技术设计 | 解决的问题 |
| --- | --- |
| Typed Agent Bridge + Adapter Registry | 不同 harness 的 CLI、历史格式和交互协议不同。统一的 `discover/create/history/send/status/interrupt/kill` 契约让 Web、MCP 和 Fleet 不需要为每个 harness 写一套生命周期逻辑。 |
| tmux session 托管 | Agent 不再依赖当前 SSH 或浏览器连接。每个会话拥有稳定的 tmux 资源，支持断线存活、重新连接、输入注入、中断和销毁。 |
| FastAPI REST + WebSocket | REST 适合创建、查询、发送和销毁等可靠控制操作；WebSocket 适合 Claude/Codex 的实时增量输出。两者互补，避免把所有场景都绑定到长连接。 |
| FastMCP + MCP Apps | 外部 Agent 可以直接发现 harness、创建 session、配置 owner 凭据、发送消息、读取历史、检查状态、中断和销毁 session，并可打开 MOSS 的嵌入式 UI。 |
| 标准化 Session/Message IR | JSONL、SQLite 和 TUI pane 输出统一为稳定的 session/message/status/capabilities 结构，前端、MCP、Worker 和历史仓库共享同一份语义。 |
| Fleet Worker + 全局 session ID | 多台机器上的 MOSS 通过 Worker API 和 `node:harness:session` 全局 ID 互相发现并路由请求，调用方不需要知道目标进程实际在哪台机器。 |
| Owner-scoped home 和启动注入 | 每个逻辑用户拥有独立的 harness home、配置和凭据。启动 session 时只注入该 owner 的环境，避免多个用户或多个 API profile 串配置。 |
| 私有 Launcher | API key 不直接出现在 tmux scrollback；MOSS 通过权限收紧的临时 launcher 写入启动环境，执行后删除。 |
| SQLite + GPFS/BOS 快照 | 对话历史可以归一化落盘，并按 owner 生成快照，支持机器迁移、恢复和离线交接；这条链路目前默认关闭，见下文。 |

## 当前工程边界

### 1. History：能力有了，但持久化链路还不够轻

History 同时涉及 session 发现、各 harness 的历史解析、消息归一化、SQLite 写入、GPFS 快照和可选的 BOS 上传。完整同步如果和在线请求共享线程、磁盘或长耗时 I/O，容易放大延迟，表现为列表和历史页面卡顿。

因此当前服务默认不启动周期性 History DB 同步。只有同时设置以下变量才会启动后台同步：

```bash
MOSS_SESSION_HISTORY_STORE_ENABLED=1
MOSS_SESSION_DB_SYNC_ENABLED=1
```

恢复默认关闭状态可以显式设置：

```bash
MOSS_SESSION_HISTORY_STORE_ENABLED=0
MOSS_SESSION_DB_SYNC_ENABLED=0
```

后续要把 History 做 solid，重点不是再增加一个缓存，而是把在线查询和离线持久化彻底解耦：增量游标、限额批处理、独立 worker、可取消 I/O、按 session/owner 隔离队列，并对大历史采用分页和 lazy load。

### 2. Cluster：路由模型完整，但在线 fan-out 和长链路需要收敛

Cluster 支持节点注册、心跳、session 列表聚合、创建、发送、状态、历史、中断和删除。问题在于跨节点列表和操作会引入 HTTP fan-out、节点超时、缓存失效和长连接事件流；当某个节点慢或不可达时，整体请求体验会被拖慢。

所以当前默认只运行 standalone Fleet。Cluster API 只有在显式打开时才挂载：

```bash
MOSS_CLUSTER_ENABLED=1
MOSS_FLEET_MODE=controller   # 或 worker
```

单机服务保持关闭 Cluster 的配置：

```bash
MOSS_CLUSTER_ENABLED=0
MOSS_FLEET_MODE=standalone
```

后续要把 Cluster 做 solid，需要把控制面和数据面分离，采用 bounded fan-out、短超时和部分结果返回，事件订阅使用可恢复的游标/断线重连，避免一个慢节点阻塞整个 session 列表。

### 3. `cc_switch`：核心问题在 harness 的进程状态模型

`cc_switch` 的目标是切换 API profile 或模型。对于主要依赖进程环境变量的 harness，进程启动后环境变量不能直接被 MOSS 改写；强行切换只能重启进程，容易丢失当前 TUI 状态，或者留下旧配置。

Claude/Codex 当前的 reload 更接近“退出后 resume”：同步配置、结束 pane 内进程，再用原 session id 恢复。这条路径可用，但对 harness 的启动参数、恢复语义和终端状态有较强依赖。

Pi 的模型配置放在 owner-scoped `PI_HOME/PI_CODING_AGENT_DIR` 下，MOSS 可以改写 `models.json/config.json`，再发送 `/reload` 和 `/model`。因此 Pi 这类支持运行时 reload、配置文件重读的 harness 更适合实现无损 profile/model 切换。

Pi 的 EBill switch 扩展已经补上运行时自动切换：启动时从 `/models` 发现候选并选中 active target；遇到 408/409/425/429、5xx 或可重试网络错误时，按 `provider/model` 记录 cooldown，从同 profile 的下一个模型开始 round-robin，再跨 profile 选择。切换发生在 Pi 内置 retry 之前，因此重放的是同一条 user turn，不会额外注入重复消息；一次 retry 链中已经失败的 target 不会立即回跳，候选耗尽后由有限 retry budget 正常结束。

```text
/ebill auto on
/ebill auto off
/ebill auto status
/ebill use <profile> [model]
/ebill refresh [profile|all]
/models
```

设置页的 Pi 配置支持多个 owner-scoped API profile。每个 profile 保存名称、OpenAI-compatible base URL、独立 SK 和可选默认模型，默认 profile 名称为 `ebill`；启动时 MOSS 写入 Pi home 的 `ebill-profiles.json`，Pi 在 `session_start` 对每个 profile 请求 `/models`，过滤 embedding/rerank 等非 agent 模型并注册到原生模型选择器。因此可以直接用 `/models` 在不同 EBill base/SK 和模型之间切换，`/ebill auto` 负责请求失败时的自动 fallback。

Pi live config 面板打开或切换 profile 时会先探活该 profile 的 `/models`，只有探活返回的 agent 模型才会进入下拉框；`Apply & Reload` 会同步 profile 配置、发送 `/reload`，再发送 `/model ebill-<profile>/<model>`，避免手填不存在或不可用的模型。

这条链路使用三层测试约束：纯函数测试覆盖状态分类、`Retry-After`、cooldown 和候选排序；扩展集成测试覆盖配置落盘、事件去重及 auto off；完整 Pi 测试使用本地 OpenAI-compatible server 验证请求序列确实是模型 A 返回 429 后由模型 B 完成同一 turn，并覆盖全部候选限流时不回跳的失败闭环。

后续 `cc_switch` 应优先抽象成 harness capability，而不是假设所有 harness 都能热切换：

```text
supports_hot_reload
supports_model_command
supports_process_resume
config_scope: env | file | api
```

## 当前推荐运行策略

- 单机日常使用：保持 `MOSS_FLEET_MODE=standalone`，不要打开 `MOSS_CLUSTER_ENABLED`。
- 追求交互响应：保持 History DB 周期同步关闭，只按需读取当前 session 历史。
- 需要归档或迁移：在低峰期手动执行 History sync，而不是让它和在线请求长期竞争资源。
- 需要 profile/model 热切换：优先使用 Pi 或其他明确支持 reload 的 harness；对 Claude/Codex 采用可见的 resume/restart 流程。

这份边界记录不代表功能废弃，而是明确当前服务的可靠默认值和下一阶段的工程优先级。
