# Antigravity CLI (agy) 适配

MOSS 将 Google Antigravity 的原生 `agy` CLI 作为独立 harness。新建会话时选择 **Antigravity**，或运行：

```sh
moss agent start agy --dir /path/to/project --name agy-project
```

## 安装与登录

按 [Antigravity CLI 官方安装说明](https://antigravity.google/docs/getting-started/?tab=cli) 安装 `agy`，让 MOSS 服务进程的 PATH 能找到它。也可以为 MOSS 服务配置原生可执行文件的绝对路径：

```sh
export MOSS_AGY_BIN=/path/to/agy
```

每个 MOSS 用户有独立的 AGY HOME。首次启动时，在该会话的 **Remote** 终端完成 AGY 的原生偏好设置和账户登录；宿主用户已有的 AGY 登录不会自动复制。登录数据由 AGY 保存在该用户 HOME 下的 `.gemini/antigravity-cli/`。

也可以在 MOSS 的 Agent 设置中填写可选的 **Gemini API Key** 和默认模型。配置只作用于该用户的新会话；清空 API Key 后，新会话使用原生账户登录。修改默认模型不会覆盖已经运行的会话。

MOSS 通过原生 `--settings` 提供本次会话的状态回调，不修改用户已有的 `settings.json`。HOME 只在原生 AGY 子进程上切换，MOSS 和终端 shell 使用原来的 HOME。

## 支持范围

- 原生 tmux 会话创建、完整 UUID 恢复、Remote 终端。
- Chat 发送、HTTP 历史与分页、工具调用及结果、停止生成、关闭当前 pane。
- `/commands` 打开 MOSS 命令菜单，使用 AGY 的原生命令和该用户/项目的原生技能。
- `/model`、`/effort`、`/config`、`/permissions`、`/resume`、`/skills`、`/context`、`/mcp` 等原生弹窗。
- 原生命令审批保留完整命令和选项；支持键盘、移动端方向键、Enter、Tab、翻页和 Esc。
- 原生状态、模型、上下文用量和审批等待状态。
- `/clear` 后保留原历史，并跟随同一 pane 的新会话。
- MOSS 的会话列表、搜索、固定、分享及集群 harness 筛选。

会话身份来自 AGY 的原生 conversation UUID；发送目标使用稳定的 tmux pane ID。窗口名称和窗口编号变化不会用于推测另一条会话。没有确定 UUID 的新 pane 使用临时 ID，原生身份确认后再切换。旧 UUID 不再活动时，发送会被拒绝。

MOSS 创建的会话会自动启用状态回调。身份同时核对 AGY 进程当前持有的原生 presence 会话锁；`/statusline` 关闭回调后，`/clear` 和 `/resume` 仍会跟随当前 UUID。AGY 会保留旧 SQLite 文件句柄，因此不能按旧数据库、最新文件或工作目录推测当前对话。对于外部手工启动的 AGY，也使用明确的原生进程证据，否则保留临时状态。

AGY 的历史以原生 step JSONL 读取，隐藏用户输入附带的内部元数据，并合并同一步骤的增量文本和工具事件。原生 `PLANNER_RESPONSE.tool_calls` 显示为工具卡片，相邻单个工具的 `GENERIC` 结果显示为工具输出；未关联到单个并行工具的结果保留为原文，不编造关联。网页历史快速路径直接读取已验证的日志，不在每次历史轮询时扫描所有会话。历史通过 HTTP 轮询更新。此适配暂不提供 MOSS headless 模式、MOSS 原生 fork 按钮或 ACP；可以在 Remote 中使用 AGY 自身的命令。

状态和历史索引保存在 `$MOSS_HOME/agy/`，默认是 `~/.moss/agy/`。AGY 1.5.25 的状态回调可能报告旧的 `antigravity` 日志目录；适配会按相同原生 UUID 和子进程 HOME 定位实际的 `antigravity-cli` 目录，不按文件修改时间或工作目录猜测会话。

## 验证

适配针对官方 Linux AGY **1.5.25** 验证。测试覆盖同目录多窗口、窗口改名和编号变化、清空与新 UUID、旧身份拒绝、原生历史、增量步骤、用户隔离和启动参数。

真实 CLI 的模型请求使用本地 HTTPS 模拟端点。完整检查使用真实 MOSS HTTP handlers、真实 AGY 和 Playwright 浏览器，覆盖空窗口首条中文多行 Chat、HTTP 历史、命令菜单、技能、原生弹窗、后台审批、批准/拒绝、移动端按键、Esc 后焦点恢复、首次临时 ID 命令、窗口改名/改编号、关闭 statusline 后 clear、新历史隔离和 Remote attach。另有桌面/短屏/窄屏的 12 组原生弹窗捕获，并执行网页检测与裁剪校验。未验证真实 Antigravity 账户 OAuth 或生产模型调用。

可以在安装了 MOSS Python 依赖、Node.js 和 Playwright 的环境重跑：

```sh
python scripts/check_agy_integration.py --agy-bin /path/to/agy
```

如果浏览器使用另一个 Python，添加 `--browser-python /path/to/python`；也可以通过 `--chrome /path/to/chrome` 指定 Chromium。检查使用独立 tmux server 和临时 HOME，不下载 AGY。结果 JSON 会给出 `/tmp/moss-agy-check-*` 下的截图和原生捕获目录。

对应的可选 pytest 入口是 `tests/test_agy_native_integration.py`，用 `MOSS_TEST_AGY_BIN` 开启；`MOSS_TEST_BROWSER_PYTHON` 和 `MOSS_TEST_CHROME` 可指定浏览器环境。

官方参考：[会话](https://antigravity.google/docs/cli/conversations/)、[状态回调](https://antigravity.google/docs/cli/statusline/)、[CLI 参数](https://antigravity.google/docs/cli/reference/)。
