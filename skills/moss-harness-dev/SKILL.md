---
name: moss-harness-dev
description: Use when developing MOSS harness integrations, adding a new agent bridge adapter, wiring per-owner secrets, startup/bootstrap support, UI support, or WebBridge validation for Claude/Codex/Grok/OpenCode/Gemini/OpenClaw-style harnesses.
---

# MOSS Harness Development

Use this skill when adding or debugging a MOSS harness.

## Ground Rules

- Work in the requested dev tree. Do not restart or edit the production MOSS service unless the user explicitly asks.
- Prefer Agent Bridge APIs over harness-specific frontend branches.
- Treat MOSS as a harness-agnostic meta communication layer. Keep worker = node-level daemon, session = resource managed by a worker.
- Session ids for tmux-only harnesses should be stable and prefixed, e.g. `tmux:<tmux_name>`.
- Owner isolation is required: secrets are stored per logical owner and injected only when MOSS starts that owner's session.
- Do not expose API keys in tmux scrollback. Use launcher scripts under `~/.moss/launchers`.

## Files To Inspect First

- `moss/agent_bridge/base.py`
- `moss/agent_bridge/builtin.py`
- `moss/agent_bridge/registry.py`
- `moss/session_manager.py`
- `moss/agent_secrets.py`
- `moss/services/agent_sessions.py`
- `moss/static/index.html`
- `moss/cli.py`
- `scripts/bootstrap.sh`
- Existing tests under `tests/test_agent_*` and `tests/test_session_discovery.py`

## Adapter Checklist

1. Add or extend a harness class in `moss/agent_bridge/builtin.py`.
2. Implement:
   - `discover_sessions`
   - `get_session`
   - `create_session`
   - `get_history`
   - `send_message`
   - `get_status`
   - `interrupt` / `kill_session` when supported
3. Register it in `moss/agent_bridge/registry.py`.
4. Keep history messages normalized:
   - `role`: `user`, `assistant`, `tool_result`, etc.
   - `content` or `parts`
   - stable non-duplicated `uuid`
5. For TUI harnesses, parse pane output into chat messages. Filter prompt boxes, spinners, elapsed-time rows, shortcuts, and shell launcher lines.
6. Add focused parser tests with realistic tmux pane captures.

## Secrets And Home

- Extend `moss/agent_secrets.py`:
  - add harness keys to `HARNESS_SECRET_FIELDS`
  - write a per-owner harness home under `~/.moss/agent_homes/<owner>/<harness>`
  - return only that harness's env from `launch_env`
- Avoid provider-specific key names if they trigger unwanted CLI behavior. For custom gateways, prefer `MOSS_<HARNESS>_API_KEY` instead of colliding with vendor defaults.
- Session creation must pass `owner_user_id` and `owner_username` into `create_tmux_session`.

## Frontend Checklist

- Use generic helpers in `moss/static/index.html`:
  - `sessionKind`
  - `agentDisplayName`
  - `agentAvatar`
  - `agentHistoryUrl`
  - `agentSendUrl`
  - `agentStatusUrl`
- Avoid harness-specific restore logic that can override current selection. Any async selection callback needs a stale-callback guard such as `selectionEpoch`.
- Assistant messages without `parts` must render `content`.
- HTTP-only harnesses need polling after send; WebSocket paths should return empty for unsupported harnesses.

## Event/Fleet Checklist

- New harnesses should surface enough metadata for normalized events: `sessionId`, `localSessionId`, `harness`, `cwd`, `cwdShort`, `tmuxSession`, `ownerUserId`, `ownerUsername`.
- Completion/activity notifications should publish harness-agnostic events through `moss.event_bus`.
- Cross-node awareness should use `/ws/fleet/events` first and `/api/fleet/events?since=...` as fallback.
- Global ids must stay `node_id:harness:local_session_id`; do not invent harness-specific global id formats.

## Bootstrap Checklist

- Install external CLIs with explicit proxy handling. On restricted networks `no_proxy=*` can break external downloads, so set `no_proxy=""` during downloads.
- Restore loopback no-proxy behavior for runtime calls (`127.0.0.1,localhost`, plus any `MOSS_NO_PROXY_EXTRA`).
- Add a setup script for fragile config formats instead of writing TOML/JSON in shell.
- Bootstrap should be optional for new harnesses: failed install warns and continues.

## Validation

Run focused tests:

```bash
python3.10 -m pytest -q tests/test_agent_bridge_fleet.py tests/test_agent_secrets.py tests/test_session_discovery.py tests/test_cli_agent.py tests/test_ownership_preferences.py
python3.10 -m compileall -q moss
```

Restart only the requested dev port, for example:

```bash
MOSS_PORT=8602 APP_PYTHON=${APP_PYTHON:-python3} MOSS_DISABLE_BACKGROUND_TASKS=1 \
LOG_FILE=/tmp/moss_dev_8602.log \
PID_FILE=/tmp/moss_dev_8602.pid \
bash scripts/restart_moss.sh
```

Use WebBridge for UI acceptance:

- Select the new harness from the sidebar filter.
- Click a live session.
- Send a short deterministic prompt.
- Confirm network request hits `/api/agent/sessions/<encoded_session_id>/send`.
- Confirm tmux receives the prompt.
- Wait longer than the UI refresh interval and verify the selected session does not change.
