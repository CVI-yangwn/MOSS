<p align="center">
  <img src="docs/assets/moss-banner.jpg" alt="MOSS — Unified Control Plane for AI Coding Agents" width="100%" />
</p>

<h1 align="center">MOSS</h1>

<p align="center">
  <strong>多 Harness AI 编程会话的统一 Web 控制面板</strong><br />
  在一个界面里管理 <strong>Claude Code · Codex · Antigravity (AGY) · Hermes</strong> 的本地与远程 tmux 会话
</p>

---

## 核心特性

- **统一多 Harness 管理**：在一个 Web 界面中发现、创建、恢复、切换多个 Agent 会话，实时展示模型、上下文用量与运行状态。
- **持久化 tmux 后端**：基于 `tmux` 运行，浏览器关闭或 SSH 断开不影响任务执行，桌面端与移动端均可随时接回。
- **原生 TUI + 现代聊天双体验**：流式 Markdown / 代码高亮 / 工具调用折叠，遇到交互式 TUI 菜单自动弹出嵌入式终端，支持多窗格分屏平铺。
- **跨 Harness 接管与协作**：支持会话 Fork、无损接管（Takeover）、多 Agent 编排协作与完成提醒（页面 / 微信推送）。
- **默认零侵入配置**：默认直接沿用本机 CLI / OAuth 环境（`system` 模式），多人共用主机时可按需开启隔离配置（`isolated` 模式）。

---

## 环境要求

- Linux / macOS
- Python `>= 3.10`
- `tmux`
- `ttyd`（可选，用于嵌入式 Web 终端；Linux 由引导脚本自动下载，macOS 可通过 `brew install ttyd` 安装）
- 至少一个已安装（或通过脚本安装）的 Agent CLI：`claude` / `codex` / `agy` / `hermes`

---

## 安装

### 方式一：一键引导安装（推荐）

自动创建隔离虚拟环境 `~/.moss/venv`、安装依赖并引导完成初始配置与启动：

```bash
git clone https://github.com/CVI-yangwn/MOSS.git moss
cd moss
bash scripts/bootstrap.sh
```

常用参数（非交互 / 多用户快速安装）：

```bash
# 指定端口并跳过 CLI 工具链重复安装（本机已装好 claude/codex 等）
MOSS_PORT=8602 MOSS_SKIP_INSTALL=1 bash scripts/bootstrap.sh

# 指定当前用户隔离目录
MOSS_OWNER=<username> MOSS_PORT=8602 bash scripts/bootstrap.sh
```

### 方式二：手动轻量安装

如果本机已经装好所需 Agent CLI 与 `tmux`，可直接用虚拟环境安装 Python 包：

```bash
git clone https://github.com/CVI-yangwn/MOSS.git moss
cd moss
python3 -m venv ~/.moss/venv
~/.moss/venv/bin/pip install -U pip setuptools wheel
~/.moss/venv/bin/pip install -e .
```

---

## 使用

### 1. 启动与重启服务

```bash
# 方式 A：使用内置重启脚本（推荐，带依赖检查与健康探测）
MOSS_PORT=8602 bash scripts/restart_moss.sh

# 方式 B：直接通过 CLI 前台启动
~/.moss/venv/bin/moss start --port 8602
```

如需后台保活守护（进程异常退出自动拉起）：

```bash
MOSS_PORT=8602 nohup bash scripts/watchdog.sh > /tmp/moss_watchdog.log 2>&1 &
```

健康检查：

```bash
curl --noproxy '*' -fsS http://127.0.0.1:8602/health
```

### 2. 打开 Web 界面

启动后在浏览器访问：

```text
http://<server-ip>:8602
```

- **本机（`127.0.0.1`）**：默认免鉴权直连。
- **局域网 / 远程访问**：首次打开需输入访问 Token，可通过 `cat ~/.moss/access_token` 查看（或通过 `MOSS_ACCESS_TOKEN` 环境变量自定义）。

常用界面操作：

1. **新建会话**：点击左侧 `+`，选择工作目录与 Harness（Claude Code / Codex / AGY / Hermes）。
2. **多窗格分屏**：拖拽或使用顶部布局按钮将多个会话并排平铺。
3. **无损接管（Takeover）**：在会话菜单选择「无损接管」，可将当前上下文与 Git 状态打包移交给另一种 Harness 继续工作。
4. **设置与凭据**：在 `Settings` 中管理模型、通知（含微信推送）及隔离 API Key。

### 3. CLI 快捷命令

（如未将虚拟环境加入 `PATH`，先执行 `export PATH="$HOME/.moss/venv/bin:$PATH"`）

```bash
# 列出当前会话
moss agent list

# 启动新会话 / 发送消息 / 查看状态
moss agent start claude --dir /path/to/project
moss agent send <session_id> "请运行单元测试并总结结果"
moss agent status <session_id>

# 多机集群接入与跨节点查看
moss cluster join http://<peer-ip>:8602 --token <cluster_secret>
moss cluster sessions
```

### 4. MCP 接入（可选）

MOSS 内置 MCP Server，可供外部 Agent 发现并协作操作会话（建议指向 `~/.moss/venv/bin/python`）：

```json
{
  "mcpServers": {
    "moss": {
      "command": "/path/to/home/.moss/venv/bin/python",
      "args": ["-m", "moss.mcp_server"],
      "env": {
        "MOSS_URL": "http://127.0.0.1:8602"
      }
    }
  }
}
```

### 5. 一键安装跨 Harness 安全放行策略（可选）

MOSS 提供一套开箱即用的跨 Harness 权限预设（**日常命令自动放行 + `/tmp/` 内 `rm` 放行 + 硬拦截 `git push` / `git reset --hard` / `git clean` / `sudo` / `/tmp/` 外 `rm -rf` + 普通 `rm` 与 `kill`/`pkill` 弹确认**），统一覆盖 Claude Code、Codex、Antigravity 与 Hermes：

```bash
# 预览将要修改的配置文件（不写入）
python3 scripts/install_safety.py --dry-run

# 自动检测已安装的 Harness 并增量合并（自动备份原配置，不覆盖 API Key 与自定义设置）
python3 scripts/install_safety.py

# 仅安装指定 Harness，或一键卸载守卫 Hook
python3 scripts/install_safety.py --harness claude,codex,agy,hermes
python3 scripts/install_safety.py --uninstall
```

---

## 常用环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MOSS_HOST` | `0.0.0.0` | 监听地址（`127.0.0.1` 仅本机 / `0.0.0.0` 全网卡，安装时可交互选择） |
| `MOSS_PORT` | `8602` | Web 服务监听端口 |
| `MOSS_ACCESS_TOKEN` | 自动生成 | 远程访问鉴权密码（安装时可交互自定义，写入 `~/.moss/access_token`） |
| `MOSS_HOME` | `~/.moss` | 运行状态、凭据、历史与用户隔离目录 |
| `MOSS_TOOL_HOME` | `$MOSS_HOME/tools` | 托管工具链目录（Node / CLI 等） |
| `MOSS_OWNER` | 当前系统用户 | 多用户共享主机时的默认身份标识 |
| `MOSS_URL` | 自动探测 | CLI / MCP / Hook 连接 MOSS 时的地址覆盖 |

---

## 开发与验证

```bash
# 安装测试依赖并运行测试
~/.moss/venv/bin/pip install -e ".[dev]"
~/.moss/venv/bin/python -m pytest tests/

# 修改后重启服务
MOSS_PORT=8602 bash scripts/restart_moss.sh
```

---

## License

本项目采用 [MIT License](LICENSE) 开源。
