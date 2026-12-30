"""Background loops and the startup/shutdown sequence of the MOSS server."""

import asyncio
import logging
import os
import subprocess

from .services.task_board import codex_adapter
from .services.codex_recovery import claude_transient_recovery, codex_429_recovery
from .fleet import fleet_runtime
from .sessions.claude_discovery import discover_sessions
from .experience.distiller import scan_jsonl_for_signals, run_distill
from .core.state import RECOVERABLE_ERROR_PATTERNS, IMMEDIATE_RECOVERY_PATTERNS
from .core.state import set_main_event_loop

_sync_task = None
_session_history_task = None
_orchestrator_task = None
_wechat_notify_task = None
_flywheel_counter = 0
_stall_tracker: dict[str, int] = {}  # session_id → consecutive stall count
_recovery_cooldown: dict[str, float] = {}  # session_id → last recovery timestamp


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _capture_pane_tail(session_id: str) -> str | None:
    """Capture last 10 lines of a session's tmux pane."""
    from .sessions.claude_discovery import _find_session_tmux_pane
    pane, _ = _find_session_tmux_pane(session_id)
    if not pane:
        return None
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", pane, "-p", "-S", "-10"],
            capture_output=True, text=True, timeout=3,
        )
        return result.stdout if result.returncode == 0 else None
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return None


async def _memory_sync_loop():
    """Periodically run flywheel and verification background checks."""
    while True:
        await asyncio.sleep(60)
        # Flywheel: scan signals + distill every 5 minutes
        global _flywheel_counter
        _flywheel_counter += 1
        if _flywheel_counter % 5 == 0:
            try:
                n = await asyncio.to_thread(scan_jsonl_for_signals)
                if n > 0:
                    result = await asyncio.to_thread(run_distill)
                    if result.get("new_rules"):
                        logging.info(f"Flywheel: {n} signals → {result['new_rules']} new rules")
            except Exception as e:
                logging.warning(f"Flywheel error: {e}")
        # Auto-recovery: DISABLED (detection not accurate enough, causes false positives)
        # TODO: re-enable with better heuristics (e.g. check if session is truly stuck vs just has error in scroll history)
        # Verification: check sessions that transitioned from active to idle
        if _flywheel_counter % 5 == 3:
            try:
                from .services.verification import run_verification
                sessions = await asyncio.to_thread(discover_sessions)
                current_active = {s["sessionId"] for s in sessions if s.get("alive")}
                prev_active = getattr(_memory_sync_loop, "_prev_active", set())
                just_idled = prev_active - current_active
                _memory_sync_loop._prev_active = current_active
                for sid in just_idled:
                    # Find cwd for this session
                    meta = next((s for s in sessions if s.get("sessionId") == sid), None)
                    cwd = meta.get("cwd", "") if meta else ""
                    if cwd:
                        result = await asyncio.to_thread(run_verification, sid, cwd, None)
                        logging.info(
                            f"Verification [{result['overall_verdict']}] for {sid[:8]} in {cwd}"
                        )
            except Exception as e:
                logging.warning(f"Verification loop error: {e}")

async def startup(mcp_app, mcp_exit_stack):
    global _sync_task, _session_history_task, _orchestrator_task, _wechat_notify_task
    set_main_event_loop(asyncio.get_running_loop())
    # The streamable HTTP transport keeps per-session state that only comes up in
    # its own lifespan. FastAPI does not run a sub-app's lifespan, so enter it
    # here - before the background-task early return below. Failure is logged
    # rather than raised: a broken MCP transport must not keep the box's session
    # manager from starting.
    try:
        if mcp_app is not None:
            await mcp_exit_stack.enter_async_context(mcp_app.router.lifespan_context(mcp_app))
    except Exception as exc:  # noqa: BLE001
        logging.warning("MCP transport startup failed; /mcp will not serve: %s", exc)
    await fleet_runtime.start()
    try:
        from .services.rules import migrate_legacy_store
        migration = await asyncio.to_thread(migrate_legacy_store)
        if migration["found"]:
            logging.info("Legacy heuristic migration: %s", migration)
    except Exception as e:
        logging.warning("Legacy heuristic migration failed: %s", e)
    try:
        from .services.hermes_hooks import install_hermes_lifecycle_hooks
        outcome = await asyncio.to_thread(install_hermes_lifecycle_hooks)
        if outcome.get("changed"):
            logging.info("Hermes lifecycle hooks registered: %s", outcome)
    except Exception as exc:  # noqa: BLE001
        logging.warning("Hermes lifecycle hook registration failed: %s", exc)
    try:
        from .services.orchestration.events import orchestrator_event_loop
        _orchestrator_task = asyncio.create_task(orchestrator_event_loop())
    except Exception as exc:  # noqa: BLE001
        logging.warning("Orchestrator loop startup failed: %s", exc)
    try:
        from .services.wechat_notifier import wechat_notify_loop
        _wechat_notify_task = asyncio.create_task(wechat_notify_loop())
    except Exception as exc:  # noqa: BLE001
        logging.warning("WeChat notifier loop startup failed: %s", exc)
    try:
        from .services import claude_headless
        resumed = await asyncio.to_thread(claude_headless.resume_queues)
        if resumed:
            logging.info("Resumed queued headless messages for %d session(s)", resumed)
    except Exception as e:  # noqa: BLE001
        logging.warning("Headless queue resume failed: %s", e)
    if fleet_runtime.config.disable_background_tasks:
        logging.info("Background tasks disabled by MOSS_DISABLE_BACKGROUND_TASKS=1")
        return
    # Legacy global Codex setup is opt-in; owner-scoped CODEX_HOME is refreshed
    # on session launch.
    asyncio.create_task(asyncio.to_thread(_setup_codex_on_startup))
    asyncio.create_task(asyncio.to_thread(_warm_agent_session_cache_on_startup))
    _sync_task = asyncio.create_task(_memory_sync_loop())
    asyncio.create_task(_codex_poll_loop())
    asyncio.create_task(_claude_recovery_loop())
    asyncio.create_task(_spilled_image_prune_loop())
    if _bool_env("MOSS_SESSION_HISTORY_STORE_ENABLED", False) and _bool_env("MOSS_SESSION_DB_SYNC_ENABLED", False):
        _session_history_task = asyncio.create_task(_session_history_sync_loop())
    else:
        logging.info("Session DB periodic sync disabled; set MOSS_SESSION_HISTORY_STORE_ENABLED=1 and MOSS_SESSION_DB_SYNC_ENABLED=1 to enable")


async def _spilled_image_prune_loop():
    """Every 6h drop history-image cache files unused for 7 days."""
    from .api.agent import prune_spilled_images
    while True:
        try:
            removed = await asyncio.to_thread(prune_spilled_images)
            if removed:
                logging.info("Pruned %d spilled history image(s)", removed)
        except Exception as exc:  # noqa: BLE001
            logging.warning("Spilled image prune failed: %s", exc)
        await asyncio.sleep(6 * 3600)


async def shutdown(mcp_exit_stack):
    global _orchestrator_task, _wechat_notify_task
    try:
        await mcp_exit_stack.aclose()
    except Exception as exc:  # noqa: BLE001 - shutdown must not mask other cleanup
        logging.warning("MCP transport shutdown failed: %s", exc)
    if _wechat_notify_task:
        _wechat_notify_task.cancel()
        try:
            await _wechat_notify_task
        except asyncio.CancelledError:
            pass
        _wechat_notify_task = None
    if _orchestrator_task:
        _orchestrator_task.cancel()
        try:
            await _orchestrator_task
        except asyncio.CancelledError:
            pass
        _orchestrator_task = None
    await fleet_runtime.stop()



def _setup_codex_on_startup():
    """Optionally run legacy global Codex setup at startup."""
    if os.environ.get("MOSS_ENABLE_GLOBAL_CODEX_SETUP", "").strip().lower() not in {"1", "true", "yes", "on"}:
        logging.info("Global Codex setup disabled; owner-scoped CODEX_HOME is refreshed on session launch")
        return
    repo_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(repo_dir, "scripts", "setup_codex.py")
    if not os.path.isfile(script):
        return
    try:
        result = subprocess.run(
            ["python3", script],
            capture_output=True, text=True, timeout=20,
        )
        out = (result.stdout or result.stderr or "").strip()
        if out:
            logging.info("Codex setup: %s", out.replace("\n", " | "))
    except Exception as e:
        logging.warning("Codex setup failed: %s", e)


def _warm_agent_session_cache_on_startup():
    """Warm slow harness discovery in the background without blocking startup."""
    try:
        from .services.agents.discovery import warm_agent_session_cache

        warm_agent_session_cache()
    except Exception as e:
        logging.warning("Agent session cache warmup failed: %s", e)


async def _codex_poll_loop():
    """Poll Codex tasks and recover bounded terminal 429 failures."""
    try:
        interval = max(1.0, float(os.environ.get("MOSS_CODEX_POLL_INTERVAL", "3")))
    except ValueError:
        interval = 3.0
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(codex_adapter.poll_all)
        except Exception as e:
            logging.warning(f"Codex poll error: {e}")
        try:
            await asyncio.to_thread(codex_429_recovery.poll_all)
        except Exception as e:
            logging.warning("Codex 429 recovery poll error: %s", e)


async def _claude_recovery_loop():
    """Retry Claude Code turns that ended on a transient gateway error.

    Runs separately from the Codex poller: Claude panes need a different error
    parser, and a gateway quota outage hits many sessions at once, so this keeps
    its own interval and its own send cap.
    """
    try:
        interval = max(1.0, float(os.environ.get("MOSS_CLAUDE_TRANSIENT_POLL_INTERVAL", "5")))
    except ValueError:
        interval = 5.0
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(claude_transient_recovery.poll_all)
        except Exception as e:
            logging.warning("Claude transient recovery poll error: %s", e)


async def _session_history_sync_loop():
    """Persist normalized session histories and refresh the GPFS SQLite snapshot."""
    from .services.session_history_store import sync_and_snapshot

    interval = max(60, int(os.environ.get("MOSS_SESSION_DB_SYNC_INTERVAL", "300")))
    while True:
        try:
            result = await asyncio.to_thread(sync_and_snapshot)
            if result.get("success"):
                sync = result.get("sync") or {}
                snapshot = result.get("snapshot") or {}
                logging.info(
                    "Session DB sync OK: %s sessions, %s messages, snapshot=%s",
                    sync.get("sessionCount"),
                    sync.get("messageCount"),
                    snapshot.get("latestPath"),
                )
            else:
                logging.warning("Session DB sync failed: %s", result)
        except Exception as e:
            logging.warning("Session DB sync loop error: %s", e)
        await asyncio.sleep(interval)
