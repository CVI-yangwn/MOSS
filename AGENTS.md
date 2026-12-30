# MOSS — Agent Guidelines (`AGENTS.md`)

`AGENTS.md` is the canonical project guide for all harnesses (Claude Code, Codex, Antigravity/AGY, Hermes). `CLAUDE.md` imports this file directly so instructions never drift.

---

## 1. Mission & Desired Outcomes

MOSS (MOSS) is a multi-harness web control plane for local/remote tmux-backed AI coding sessions (**Claude Code, Codex, Antigravity/AGY, Hermes**).

Optimize for these user-facing outcomes:
- **Uniform cross-harness experience**: Session discovery, sidebar cards, top-left model/context progress, TUI dialogs, live runtime state, and notifications should behave consistently across all supported harnesses—not just Claude/Codex.
- **Zero-surprise fidelity**: Never inject hidden context into user prompts, never hijack or silently drop user input, and never misreport a finished session as busy or a live session as gone.
- **Root-cause fixes over band-aids**: Prefer clean structural fixes over fragile regex patches or timeout hacks.

Implementation details are yours to decide within the architectural and safety boundaries below.

---

## 2. Engineering Stance (Challenge, Diagnose, Adapt)

- **Challenge assumptions constructively**: If a requested approach, existing abstraction, or prior design looks brittle or over-engineered for the actual goal, say so directly with concrete trade-offs and propose a simpler, more general alternative.
- **Diagnose from runtime evidence first**: Before changing behavior, inspect the relevant code plus real runtime artifacts (service logs `/tmp/moss_<port>.log`, `/tmp/ttyd_*.log`, live `tmux capture-pane`, actual transcripts/SQLite state). Clearly separate verified facts from hypotheses.
- **Explore alternatives when stuck**: If a fix fails verification or feels fragile (e.g. scraping complex TUI layouts), step back, explain why it failed, and try a better mechanism within scope rather than piling on retries or loosening assertions.
- **Keep scope tight**: Do not re-introduce retired subsystems (see §4) or alter unrelated files (especially `data/rules/rules.jsonl`).

---

## 3. Architecture Map & Key Constraints

| Area | Path | Key Invariants |
|---|---|---|
| FastAPI entry & lifecycle | `moss/app.py`, `moss/lifecycle.py` | Background loops (`activity_monitor`, `wechat_notifier`, `orchestrator`, etc.) must not block the asyncio event loop—run subprocess/disk I/O via `asyncio.to_thread`. |
| Harness adapters | `moss/agent_bridge/` (`agy.py`, `hermes.py`, `harnesses/{claude,codex}.py`) | Every harness must expose consistent `sessionId`, `model`, `lastUserMessage`, `statusLine`, `alive`, and `tmuxSession`/`tmuxPaneId`. |
| Transcript status & previews | `moss/session_status.py` | Use incremental byte-offset scanning (`_scan`) for JSONL transcripts so polling stays O(new bytes) and survives multi-MB tool outputs. |
| Tmux pane state & I/O | `moss/sessions/{pane_state,tmux_input,tmux_launch,claude_discovery,codex_discovery}.py`, `scripts/ttyd_attach_session.sh` | Never assume Claude-only `❯` prompts; handle all harnesses' idle/busy/dialog footers. Desktop TUI menus use embedded live `ttyd` WebSocket overlay; approvals & mobile use structured cards. |
| Notifications & presence | `moss/services/{activity_monitor,completion_notifier,lifecycle_events,wechat_notifier}.py`, `moss/api/alerts.py` | Single completion choke point (`completion_notifier`): lifecycle hooks are primary, polling is fallback. Presence is tracked per browser `clientId` (tab), never a single overwriteable slot per user. |
| Web UI | `moss/static/index.html` | Single-file Vue 3 app (no build step). All inline `<script>` blocks must pass `node --check`. |
| Runtime & restart | `scripts/restart_moss.sh`, `scripts/moss_port.sh`, `~/.moss/app_python.sh` | Multi-user host: never hardcode port `8602` or a `python3.X` path. Resolve Python via `~/.moss/app_python.sh` (or `~/.moss/venv/bin/python`) and restart with `MOSS_PORT=<port> bash scripts/restart_moss.sh`. |

---

## 4. Hard Safety & Product Boundaries

- **Credentials & secrets**: Never print, log, commit, or leak `.env`, API keys, tokens, PushPlus/WeCom/ServerChan secrets, or launcher secrets. Keep `~/.moss/*.enc` `0600`.
- **Multi-user host isolation**: Other users run their own MOSS instances and tmux sessions on this machine. Never kill processes on another user's port, never touch another user's tmux sessions or `~/.moss`, and make port discovery prefer the current UID.
- **No destructive ops**: Never run `git push`, `git reset --hard`, `git clean`, `sudo`, or `rm -rf` outside `/tmp/`. Never overwrite user `~/.claude/CLAUDE.md` or `~/.claude/settings.json` automatically on startup.
- **No proxy clobbering**: Never clear or overwrite `http_proxy` / `https_proxy` / `HTTP_PROXY` / `HTTPS_PROXY` in imports or launchers; preserve user shell environment (`source ~/.bashrc` when launching new sessions).
- **Default config mode**: New sessions default to `system` mode (user's native CLI/OAuth config); `isolated` mode is opt-in with explicit guided API key configuration.
- **Retired subsystems (do NOT revive)**: `UserPromptSubmit` context/rule injection, cross-session shared memory (`shared_memory` / `SHARED_MEMORY.md` / `AgentMemBench`), periodic `SESSION_STATE.md` writes, ASD-STE100 injection, Dynamic Tool Routing, Finish Guard, Nightly Plans / Sidecar Btw Jobs / Morning Inbox, `jarvis`, and `Pi` / `Dell-Pi`. (Keep `moss_messages` and `/api/messages*` intact.)

---

## 5. Verification & Acceptance Criteria

A change is not done until verified at the right level:
1. **Automated tests**: Run targeted `pytest` suites using the runtime Python (`~/.moss/venv/bin/python -m pytest ...`). Every bug fix must add or update a regression test that fails without the fix.
2. **Frontend syntax**: After any edit to `moss/static/index.html`, extract all inline `<script>` blocks and verify every one passes `node --check`.
3. **Shell scripts**: Run `bash -n` on any modified `.sh` script.
4. **Live service check**: When deployed to a running MOSS port, restart via `MOSS_PORT=<port> bash scripts/restart_moss.sh` and verify `curl -fsS http://127.0.0.1:<port>/health` returns `ok: true` with a fresh `pid`/`uptimeSeconds`.
5. **Honest reporting**: Report exact commands run and pass/fail counts; never present partial or skipped checks as full verification. Do not commit until the user confirms or asks.

---

## 6. Recurring Bug Watchlist（高频复发问题清单）

**Maintenance rule**: Whenever a bug recurs, requires non-obvious root-cause debugging, or uncovers a subtle cross-harness invariant, **record it here** (symptom → root cause → invariant to uphold) alongside a regression test. Remove entries only when an architectural change eliminates the failure class completely.

1. **AGY / Codex stuck in `responding` or falsely popping up TUI panel** (`pane_state.py`, `index.html`)
   - *Root causes*: (a) Matching past-tense AGY `○ Thought for ...` rows as active busy; (b) checking `_WAITING_PATTERNS` only against Claude's `❯` prompt offset instead of also AGY's composer box and Codex's `›`; (c) `_AGY_MAIN_COMPOSER_RE` allowing too few lines inside `─── > ───`, breaking on wrapped/multi-line prompts; (d) `Stop` hook not clearing `global_activity` from `busy` to `idle`; (e) sending attachment paths at column 0 (`/tmp/...`) triggered AGY's slash-command autocomplete (`No matches / ↑/↓ Navigate · enter Select · tab Complete / esc to cancel`), which frontend `_AGY_DIALOG_RE` misread as a blocking modal panel.
   - *Invariant*: Always anchor busy/waiting/dialog detection on the **last** harness composer/footer at the bottom of the pane; never place raw `/...` attachment paths at column 0 of a pasted prompt; ignore AGY's transient `tab Complete` inline autocomplete in `screenHasDialog`; and mute panel probes briefly during regular non-command message delivery.

2. **Embedded `ttyd` TUI dialog flashing / reconnecting or lagging on `Esc`** (`index.html`, `terminal.py`, `ttyd_attach_session.sh`)
   - *Root causes*: (a) `tmux resize-window` locks `window-size` to `manual` and truncates lines below AGY's `Search:` cursor, making naive `screenHasDialog` close & reopen the iframe in a loop; (b) tmux's default `escape-time` is `500ms`; (c) `detectPanelNow` reading `lines=40` scrollback reopened closed dialogs from stale history.
   - *Invariant*: Reset `window-size latest` and `escape-time 10` on attach; restore window size on detach only when `tmux list-clients` is `0`; lock `activePanelTtydUrl` per dialog lifecycle; detect only on visible screen (`lines=1`); use `postMessage` key events from embedded `ttyd` for fast exit checks.

3. **Completion alerts, `有新回复` unread badges, or WeChat `only_when_away` misfiring** (`lifecycle_events.py`, `completion_notifier.py`, `wechat_notifier.py`, `index.html`)
   - *Root causes*: (a) Calling `note_hook_seen()` on non-turn-end hooks (e.g. `PostToolUse`) silenced polling fallback for 14 days; (b) watching stale `selectedSession.value.lastActivity` instead of the live record in `sessions.value` left read sessions stuck with `有新回复`; (c) gating in-page suppression or WeChat presence on `document.hasFocus()` or a single overwriteable `_VIEWING[owner]` slot broke on iframe focus, split chat, and multi-tab browsers; (d) `break` inside `pollGlobalTtsCompletions` dropped simultaneous completions.
   - *Invariant*: Only silence polling after a verified turn-end hook with a valid tmux pane; track desktop presence per `clientId` (tab) using real user activity + visibility (excluding mobile); never drop remaining items in a completion batch.

4. **Cross-harness metadata gaps (Claude / AGY / Hermes divergence)** (`claude_discovery.py`, `session_status.py`, `agy.py`, `hermes.py`)
   - *Root causes*: (a) Reading only the last `32KB` of Claude JSONL misses `lastUserMessage` and `model` whenever tool outputs/base64 images exceed `32KB`, and misses `list`-typed multimodal user messages; (b) native tmux AGY panes lack MOSS's `statusLine` callback; (c) Hermes `sessions.input_tokens + cache_read_tokens` is cumulative across the whole session, not current context; (d) putting `""` into `live_panes` for non-tmux sessions hid all offline history sessions.
   - *Invariant*: Use incremental `_scan` fallbacks for Claude (`claude_last_user_message`, `claude_status`) and AGY (`agy_status`); read Hermes current context from `model_config._usage_anchor.prompt_tokens`; filter empty strings before set-membership checks on `live_panes`.
