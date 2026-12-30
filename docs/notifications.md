# Session-finished notifications

How "任务完成" alerts are produced, and why they can be trusted.

## Signal sources, per harness

Every harness now pushes its own "turn finished" event; screen polling is only the fallback.

| Harness | Signal | Where it is registered |
| --- | --- | --- |
| claude | `Stop` hook | owner `settings.json` (`agent_secrets._claude_moss_hooks`) |
| codex | `Stop` hook | owner `hooks.json` |
| agy | `Stop` hook | owner-scoped `$HOME/.gemini/config/hooks.json` (`_render_agy_lifecycle_hooks`); MOSS runs agy with `HOME=<owner agy home>`, so the user's real `~/.gemini` is untouched |
| hermes | `post_llm_call` shell hook (+ `pre_llm_call` marker) | the user's `~/.hermes/config.yaml` (`services/hermes_hooks.py`, see below) |
| dell-pi / pi | extension on `agent_settled` | owner-scoped `<PI_CODING_AGENT_DIR>/extensions/moss-lifecycle.ts` (`services/pi_hooks.py`) |

`scripts/hooks/moss_lifecycle_event.sh <Event> <harness>` is the single entry point. The harness is
passed by each registration (`$CC_AGENT_TYPE` is a tmux *session* variable and can be stale for a
window running another CLI). It streams the payload through a file (Hermes sends the whole
conversation), drops bulk fields, is silent on stdout/stderr (agy alone is answered with `{}`, it
parses hook stdout as strict protojson), is detached and fail-open, and posts to
`POST /api/hooks/lifecycle` (loopback only). The server understands each dialect
(`session_id` / `thread_id` / agy `conversationId`; Hermes' `extra.*`; `Stop` / `post_llm_call` /
`agent_end`), ignores user-aborted turns, delegated Hermes subagents and Stop-hook continuations, and
reports a turn that ended on an error as `outcome: error` ("任务出错"), not as "done".

### What is edited outside MOSS's own files

* **Hermes** has no per-launch hook config, so `hermes_hooks.install_hermes_lifecycle_hooks()` adds
  two entries to `~/.hermes/config.yaml` (at MOSS startup and on every Hermes launch). It is
  **insertion-only** (no YAML re-serialisation: comments and layout stay), the result is re-parsed and
  must equal the original plus exactly our entries (otherwise nothing is written), a timestamped
  `config.yaml.moss-bak-*` is taken before the first change, file mode is preserved, and consent is
  recorded in Hermes' own `shell-hooks-allowlist.json`. It never creates a config. Opt out with
  `MOSS_HERMES_HOOKS=0`.
* **Pi** only gets a file in the owner's own agent dir. Opt out with `MOSS_PI_HOOKS=0`. The extension
  only reports from `agent_settled` (the final event; `agent_end` can be followed by retries) and is
  wrapped in try/catch so it can never break Pi.

## One pipeline: `services/completion_notifier.py`

Everything goes through `publish_completion(event, source=...)`:

1. **Hook-driven sessions are never announced by polling.** The first hook a session
   sends (even `UserPromptSubmit`) marks it hook-capable (persisted in
   `$MOSS_HOME/lifecycle_hook_seen.json`); the poller then stays quiet for it, so a
   redraw, a dismissed prompt or a restart cannot fake a completion.
2. **Idempotency.** A turn key (Codex `turn_id`, else a hash of the final reply) is announced once.
3. **Collapse.** Two sources reporting the same session within 12 s are one notification.
4. **Identity.** Events carry project, tmux `session:window.pane` and window name, so the
   title reads `society · llm_query 任务完成`.
5. **Polling guards (all harnesses).** A completion whose reply is older than 180 s is
   dropped (a genuine turn end is announced within seconds). A pane with no durable
   session id (nothing but the screen vouches for it) must have been busy for >= 6 s,
   so a resize/redraw blink cannot become a "finished turn".

Sessions that are already running keep using the polling fallback until they are
restarted (CLIs read their hook config at start-up).

## Diagnosing a surprising notification

`/tmp/moss_<port>.log` records every decision:
`completion published: source=hook|poll ...`, `completion skipped (session is hook-driven)`,
`completion collapsed ...`, `completion suppressed (stale reply)`, `poll completion candidate ...`.
