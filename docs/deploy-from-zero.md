# 从 0 部署 MOSS

在一台新机器上，从 clone 到能用大约 20 秒（不含 Node 已缓存时的下载）。

## 1. 一条命令启动

```bash
git clone <moss repo> && cd moss
MOSS_OWNER=<你的用户名> MOSS_HARNESSES=claude bash scripts/bootstrap.sh
```

常用变量：

| 变量 | 作用 |
|---|---|
| `MOSS_OWNER` | 用户名。每个用户独立的 harness home、sk、历史，并生成终端命令 `claude-<用户名>` |
| `MOSS_SK` | 直接绑定 ebill one-api SK（claude/codex 共用）。不传就到网页里登录时再绑 |
| `MOSS_HARNESSES` | 只装这些 CLI，例如 `claude` 或 `claude,codex`。不传会弹多选 |
| `MOSS_PORT` | Web 端口，默认 8602 |
| `MOSS_SKIP_START=1` | 只安装配置，不启动服务 |

脚本做的事：建 venv 装依赖 → 装 Node 和官方 Claude Code CLI（都在 `~/.moss/tools`，不碰系统）→ 写 per-user 配置 → 启动 MOSS 和 ttyd → 可选模型服务（默认跳过）。

## 2. 验证

```bash
curl -s http://127.0.0.1:8602/health   # {"ok":true,...}
```

浏览器打开 `http://<机器IP>:8602`。

## 3. 绑定 SK

没传 `MOSS_SK` 时，首页发消息会提示 "no API key for claude"。点「去配置」，或在任意会话的 Settings → Agent API 填 SK。之后首页输入框直接发消息就能开新对话。

## 4. 日常

- 重启：见仓库根目录 `CLAUDE.md` 的 Development Workflow（先停 watchdog 再重启）。
- 日志：`/tmp/moss_<port>.log`。
- 终端里直接用：`source ~/.bashrc && claude-<用户名>`。

## 已知限制

- 系统 Python 没有 `python3-venv` 时会自动改用 `uv venv`。
- 机器环境里如果有全局 `ANTHROPIC_AUTH_TOKEN`，缺 SK 的检查会放行（视为所有人共用这个 token）。
- headless 会话的运行记录在 `/tmp/moss_claude_headless`，同一台机器上的多个 MOSS 实例会互相看到这些会话。
