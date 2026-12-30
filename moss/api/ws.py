"""WebSocket chat endpoint — the main real-time session interface."""

import asyncio
import hashlib
import json
import logging
import os
import subprocess
import time
from datetime import datetime, timezone

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..auth import COOKIE_NAME, CurrentUser, default_username, parse_cookie
from ..services import send_dedupe
from ..ownership import can_read_session, can_write_session
from ..sessions.claude_discovery import get_session_metadata, _find_session_tmux_pane
from ..sessions.claude_history import get_jsonl_path, parse_jsonl_line
from ..sessions.pane_state import check_tmux_waiting, check_tmux_idle, check_pending_ask_question
from ..sessions.tmux_input import send_terminal_input
from ..sessions.codex_history import parse_codex_jsonl_line
from ..sessions.codex_discovery import find_codex_tmux_for_session
from ..claude_bridge import stream_claude_response, simplify_stream_event, get_session_lock
from ..core.state import (
    BoundedUUIDSet, background_tasks, queue_tracker,
    tracker_set_active, tracker_set_queued,
    tmux_active, tmux_queues, tmux_queue_add, tmux_queue_clear,
    ensure_tmux_processor, check_pane_error,
)
from ..experience.recorder import TrajectoryRecorder

router = APIRouter()
wslog = logging.getLogger("moss.ws")

def _ws_user(websocket: WebSocket) -> CurrentUser:
    user = parse_cookie(websocket.cookies.get(COOKIE_NAME))
    if user:
        return user
    # Fallback: query param auth (mobile browsers may not persist cookies)
    quser = websocket.query_params.get("user", "").strip()
    if quser:
        return CurrentUser(user_id=f"user:{quser.lower()}", username=quser, authenticated=True)
    fallback = default_username()
    return CurrentUser(user_id=f"user:{fallback.lower()}", username=fallback, authenticated=False)


def _read_new_lines(path: str, pos: int) -> tuple[list[str], int]:
    with open(path, "r") as f:
        f.seek(pos)
        lines = f.readlines()
    return lines, os.path.getsize(path)


@router.websocket("/ws/chat/{session_id}")
async def websocket_chat(websocket: WebSocket, session_id: str):
    await websocket.accept()

    meta = await asyncio.to_thread(get_session_metadata, session_id)
    user = _ws_user(websocket)
    if meta and not can_read_session(meta, user):
        await websocket.send_json({"type": "error", "message": "Forbidden"})
        await websocket.close()
        return
    can_send = bool(meta and can_write_session(meta, user))
    _default_home = os.path.expanduser("~")
    cwd = meta.get("cwd", _default_home) if meta else _default_home
    cwd_short = os.path.basename(cwd)

    lock = get_session_lock(session_id)
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=50)
    closed = False
    own_uuids: BoundedUUIDSet = BoundedUUIDSet(maxsize=10000)
    cancel_event = asyncio.Event()
    recorder = TrajectoryRecorder(session_id, cwd)
    recorder.start()

    async def _safe_send(data: dict) -> bool:
        try:
            await websocket.send_json(data)
            return True
        except Exception:
            return False

    tmux_pane_target, _ = await asyncio.to_thread(_find_session_tmux_pane, session_id)
    is_tmux_session = tmux_pane_target is not None

    async def producer():
        nonlocal closed
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                msg_type = data.get("type")
                if msg_type == "send_message" and data.get("message"):
                    if not can_send:
                        await _safe_send({"type": "error", "message": "Read-only shared session"})
                        continue
                    message = str(data["message"])
                    client_message_id = str(data.get("clientMessageId") or "")
                    dedupe_keys = send_dedupe.keys(
                        user.user_id, session_id, meta.get("harness", "claude"), message, client_message_id
                    )
                    accepted, _ = send_dedupe.claim(dedupe_keys)
                    if not accepted:
                        await _safe_send({"type": "send_deduped", "clientMessageId": client_message_id})
                        continue
                    try:
                        queue.put_nowait(message)
                        send_dedupe.complete(dedupe_keys, {"success": True, "status": "queued", "method": "websocket"})
                        recorder.record_user_message(message)
                        tracker_set_queued(session_id, list(queue._queue), cwd_short)
                    except asyncio.QueueFull:
                        send_dedupe.release(dedupe_keys)
                        await _safe_send({"type": "error", "message": "Queue full, please wait"})
                elif msg_type == "pong":
                    pass
                elif msg_type == "cancel":
                    if not can_send:
                        await _safe_send({"type": "error", "message": "Read-only shared session"})
                        continue
                    cancel_event.set()
                    recorder.record_cancel()
                    while not queue.empty():
                        try:
                            queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    if tmux_pane_target:
                        await asyncio.to_thread(send_terminal_input, session_id, "\x03", True)
                        tmux_queue_clear(session_id)
                elif msg_type == "clear_queue":
                    if not can_send:
                        await _safe_send({"type": "error", "message": "Read-only shared session"})
                        continue
                    while not queue.empty():
                        try:
                            queue.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    await _safe_send({"type": "queue_cleared"})
        except WebSocketDisconnect:
            closed = True
        except Exception:
            closed = True

    async def consumer():
        nonlocal closed
        while not closed:
            try:
                message = await asyncio.wait_for(queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            cancel_event.clear()
            tracker_set_active(session_id, message, cwd_short)
            tracker_set_queued(session_id, [queue._queue[i] for i in range(queue.qsize())], cwd_short)

            if not await _safe_send({"type": "processing_start", "message": message[:200], "queueSize": queue.qsize()}):
                tracker_set_active(session_id, None)
                closed = True
                break

            if is_tmux_session:
                recorder.record_user_message(message)
                entry = tmux_queue_add(session_id, message, cwd_short)
                ensure_tmux_processor(session_id, cwd_short, check_tmux_idle, send_terminal_input)
                await _safe_send({
                    "type": "tmux_queued", "message": message[:200],
                    "queuePosition": len(tmux_queues.get(session_id, [])),
                    "active": tmux_active.get(session_id) is not None,
                })
                tracker_set_active(session_id, None)
                tracker_set_queued(session_id, [queue._queue[i] for i in range(queue.qsize())])
                continue

            async with lock:
                if not await _safe_send({"type": "streaming_start"}):
                    tracker_set_active(session_id, None)
                    closed = True
                    break
                cancelled = False
                try:
                    async for event in stream_claude_response(message=message, session_id=session_id, cwd=cwd, cancel_event=cancel_event):
                        if cancel_event.is_set():
                            cancelled = True
                            break
                        if event.get("uuid"):
                            own_uuids.add(event["uuid"])
                        simplified = simplify_stream_event(event)
                        if simplified:
                            recorder.record_assistant_event(simplified)
                            if not await _safe_send(simplified):
                                closed = True
                                break
                except Exception as e:
                    await _safe_send({"type": "error", "message": f"Stream error: {e}"})
                if cancelled:
                    await _safe_send({"type": "cancelled"})
                tracker_set_active(session_id, None)
                tracker_set_queued(session_id, [queue._queue[i] for i in range(queue.qsize())])
                if not await _safe_send({"type": "streaming_end"}):
                    closed = True
                    break

    async def file_watcher():
        nonlocal closed
        jsonl_path = await asyncio.to_thread(get_jsonl_path, session_id, cwd)
        if not jsonl_path:
            while not closed:
                await asyncio.sleep(3.0)
                jsonl_path = await asyncio.to_thread(get_jsonl_path, session_id, cwd)
                if jsonl_path:
                    break
            if not jsonl_path:
                return
        try:
            file_pos = os.path.getsize(jsonl_path)
        except OSError:
            file_pos = 0
        seen_uuids: BoundedUUIDSet = BoundedUUIDSet(maxsize=10000)
        while not closed:
            await asyncio.sleep(1.0)
            try:
                current_size = os.path.getsize(jsonl_path)
            except OSError:
                continue
            if current_size <= file_pos:
                continue
            try:
                new_lines, new_pos = await asyncio.to_thread(_read_new_lines, jsonl_path, file_pos)
                file_pos = new_pos
            except OSError:
                continue
            for line in new_lines:
                parsed = parse_jsonl_line(line)
                if not parsed:
                    continue
                items = parsed if isinstance(parsed, list) else [parsed]
                for item in items:
                    uuid = item.get("uuid")
                    if uuid:
                        if uuid in own_uuids or uuid in seen_uuids:
                            continue
                        seen_uuids.add(uuid)
                    if not await _safe_send({"type": "live_message", "message": item}):
                        return
                    if is_tmux_session:
                        recorder.record_assistant_event(item)

    async def heartbeat():
        nonlocal closed
        while not closed:
            await asyncio.sleep(25.0)
            if not await _safe_send({"type": "ping"}):
                closed = True
                return

    async def pane_watcher():
        nonlocal closed
        if not is_tmux_session:
            return
        last_kind = None
        last_error = None
        last_activity = None
        last_detail = None
        last_sent = 0.0
        while not closed:
            await asyncio.sleep(1.5)
            try:
                # Check JSONL-based AskUserQuestion FIRST (more accurate than tmux text matching)
                ask_data = await asyncio.to_thread(check_pending_ask_question, session_id, cwd)
                if ask_data and ask_data.get('questions'):
                    ask_key = str(ask_data.get('id', ''))
                    if last_kind != 'ask_question' or getattr(_safe_send, '_last_ask_id', '') != ask_key:
                        last_kind = 'ask_question'
                        _safe_send._last_ask_id = ask_key
                        await _safe_send({"type": "waiting_for_input", "kind": "ask_question", "message": "Claude is asking a question", "askQuestions": ask_data["questions"], "toolId": ask_data["id"]})
                else:
                    result = await asyncio.to_thread(check_tmux_waiting, session_id, tmux_pane_target)
                    if result and result.get('waiting'):
                        kind = result.get('kind')
                        choices_key = str(result.get('choices', ''))
                        if kind != last_kind or (kind in ('choice', 'panel') and choices_key != getattr(_safe_send, '_last_choices', '')):
                            last_kind = kind
                            _safe_send._last_choices = choices_key
                            msg = {"type": "waiting_for_input", "kind": kind, "message": result.get('message', ''), "context": result.get('context', '')}
                            if result.get('choices'):
                                msg["choices"] = result['choices']
                            await _safe_send(msg)
                    elif last_kind is not None:
                        last_kind = None
                        await _safe_send({"type": "waiting_resolved"})

                error = await asyncio.to_thread(check_pane_error, session_id, _find_session_tmux_pane)
                if error and error != last_error:
                    last_error = error
                    await _safe_send({"type": "error", "message": error})
                elif not error:
                    last_error = None

                active = tmux_active.get(session_id)
                queued = tmux_queues.get(session_id, [])
                idle = await asyncio.to_thread(check_tmux_idle, session_id, tmux_pane_target)
                from .activity import session_background_activity
                from ..core.state import global_activity_started_at
                ws_harness = str((meta or {}).get("harness") or (meta or {}).get("kind") or "claude")
                bg = await asyncio.to_thread(session_background_activity, meta or {}, session_id, ws_harness, tmux_pane_target or "")
                bg_active = bool(bg["background"] or bg["subagents"])
                fg_busy = bool(active or not idle)
                activity = 'busy' if fg_busy else ('background' if bg_active else ('queued' if queued else 'idle'))
                detail = (active["message"][:200] if active else (bg["detail"] if bg_active else ""))
                started_at = (
                    datetime.fromtimestamp(active["startedAt"], tz=timezone.utc).isoformat()
                    if (active and active.get("startedAt"))
                    else global_activity_started_at.get(f"{ws_harness}:{session_id}")
                )
                now_mono = time.monotonic()
                if activity != last_activity or detail != last_detail or (activity in ("busy", "background") and now_mono - last_sent > 8):
                    last_activity = activity
                    last_detail = detail
                    last_sent = now_mono
                    await _safe_send({
                        "type": "tmux_activity", "activity": activity,
                        "activeMessage": (active["message"][:200] if active else None),
                        "detail": detail or None,
                        "backgroundRunning": int(bg["background"]),
                        "subagentRunning": int(bg["subagents"]),
                        "queuedCount": len(queued),
                        "elapsed": (round(time.time() - active["startedAt"]) if active else None),
                        "startedAt": started_at,
                    })
            except Exception:
                pass

    # Task orchestration
    producer_task = asyncio.create_task(producer())
    consumer_task = asyncio.create_task(consumer())
    watcher_task = asyncio.create_task(file_watcher())
    heartbeat_task = asyncio.create_task(heartbeat())
    pane_task = asyncio.create_task(pane_watcher())

    auxiliary = {"consumer": consumer_task, "watcher": watcher_task, "heartbeat": heartbeat_task, "pane": pane_task}
    restart_counts: dict[str, int] = {k: 0 for k in auxiliary}

    try:
        while not closed:
            all_tasks = [producer_task] + list(auxiliary.values())
            done, _ = await asyncio.wait(all_tasks, return_when=asyncio.FIRST_COMPLETED)
            if producer_task in done:
                break
            for name, task in list(auxiliary.items()):
                if task in done:
                    restart_counts[name] += 1
                    if not closed and restart_counts[name] <= 10:
                        backoff = min(2 ** (restart_counts[name] - 1), 30)
                        await asyncio.sleep(backoff)
                        factory = {"consumer": consumer, "watcher": file_watcher, "heartbeat": heartbeat, "pane": pane_watcher}
                        auxiliary[name] = asyncio.create_task(factory[name]())
    except Exception:
        pass
    finally:
        closed = True
        await recorder.stop()
        queue_tracker.pop(session_id, None)
        for task in [producer_task] + list(auxiliary.values()):
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


def _codex_activity_full(
    jsonl_path: str,
    session_id: str,
    tmux_name: str,
    pid: int = 0,
) -> tuple[str, str | None, str, int, int]:
    """("busy" | "idle", turn start time, detail, bg_running, sa_running) for a Codex pane.

    The rollout's task events decide foreground busy state (kept alive past 180s
    whenever the TUI still visibly shows ``Working (... • esc to interrupt)``);
    non-daemon background shell tasks and live subagents keep the session running
    until they finish.
    """
    from .activity import _format_bg_detail
    from ..background_tasks import list_codex_background, list_codex_subagents
    from ..sessions.pane_state import check_tmux_idle, is_tmux_pane_explicitly_busy
    from ..sessions.processes import resolve_codex_pid_for_tmux
    from ..session_status import codex_turn

    if not pid and tmux_name:
        pid = resolve_codex_pid_for_tmux(tmux_name)
    has_file = bool(jsonl_path and os.path.isfile(jsonl_path))
    bg_rows = list_codex_background(jsonl_path, alive=True, pid=pid) if has_file else []
    sa_rows = list_codex_subagents(jsonl_path, alive=True) if has_file else []
    running_bg = [r for r in bg_rows if r.get("status") == "running" and not r.get("isDaemon")]
    running_sa = [r for r in sa_rows if r.get("status") == "running"]
    bg_count = len(running_bg)
    sa_count = len(running_sa)
    bg_detail = _format_bg_detail(bg_count, sa_count, False)
    bg_started = (
        (running_bg[-1].get("startedAt") if running_bg else None)
        or (running_sa[-1].get("startedAt") if running_sa else None)
    )

    turn = codex_turn(jsonl_path) if jsonl_path else None
    if turn and turn["running"]:
        fresh = False
        try:
            fresh = (time.time() - os.path.getmtime(jsonl_path)) <= 180
        except OSError:
            fresh = False
        if fresh or is_tmux_pane_explicitly_busy(tmux_name):
            return "busy", turn.get("startedAt"), bg_detail, bg_count, sa_count
        if bg_count or sa_count:
            return "background", bg_started, bg_detail, bg_count, sa_count
        return "idle", None, "", 0, 0
    elif turn:
        if bg_count or sa_count:
            return "background", bg_started, bg_detail, bg_count, sa_count
        return "idle", None, "", 0, 0
    if not check_tmux_idle(session_id, tmux_name):
        return "busy", None, bg_detail, bg_count, sa_count
    if bg_count or sa_count:
        return "background", bg_started, bg_detail, bg_count, sa_count
    return "idle", None, "", 0, 0


def _codex_activity_detail(
    jsonl_path: str,
    session_id: str,
    tmux_name: str,
    pid: int = 0,
) -> tuple[str, str | None, str, int]:
    """4-tuple compatibility wrapper: (activity, started_at, detail, bg_running)."""
    act, started_at, detail, bg_count, _sa_count = _codex_activity_full(
        jsonl_path, session_id, tmux_name, pid=pid
    )
    return act, started_at, detail, bg_count


def _codex_activity(jsonl_path: str, session_id: str, tmux_name: str, pid: int = 0) -> tuple[str, str | None]:
    """Backward-compatible 2-tuple wrapper returning (activity, started_at)."""
    act, started_at, _detail, _bg = _codex_activity_detail(jsonl_path, session_id, tmux_name, pid=pid)
    return act, started_at


@router.websocket("/ws/codex/{session_id}")
async def websocket_codex(websocket: WebSocket, session_id: str):
    """WebSocket endpoint for Codex session — real-time JSONL streaming + permission detection."""
    await websocket.accept()

    from ..sessions.codex_discovery import get_codex_session_metadata
    target = await asyncio.to_thread(get_codex_session_metadata, session_id)
    if not target:
        await websocket.send_json({"type": "error", "message": "Codex session not found"})
        await websocket.close()
        return
    if not can_read_session(target, _ws_user(websocket)):
        await websocket.send_json({"type": "error", "message": "Forbidden"})
        await websocket.close()
        return

    jsonl_path = target.get("jsonlPath", "")

    closed = False
    seen_uuids: BoundedUUIDSet = BoundedUUIDSet(maxsize=5000)

    codex_tmux = target.get("inTmux") or await asyncio.to_thread(find_codex_tmux_for_session, session_id)

    async def _safe_send(data: dict) -> bool:
        try:
            await websocket.send_json(data)
            return True
        except Exception:
            return False

    async def file_watcher():
        nonlocal closed
        if not jsonl_path:
            # Orphan session — poll tmux pane for changes
            last_hash = ""
            while not closed:
                await asyncio.sleep(2.0)
                if not codex_tmux:
                    continue
                try:
                    result = await asyncio.to_thread(
                        subprocess.run,
                        ["tmux", "capture-pane", "-pt", codex_tmux, "-S", "-50"],
                        capture_output=True, text=True, timeout=5,
                    )
                    if result.returncode != 0:
                        continue
                    content_hash = hashlib.md5(result.stdout.encode()).hexdigest()
                    if content_hash != last_hash:
                        last_hash = content_hash
                        await _safe_send({"type": "pane_update", "content": result.stdout[-3000:]})
                except Exception:
                    continue
            return

        try:
            file_pos = os.path.getsize(jsonl_path)
        except OSError:
            file_pos = 0
        while not closed:
            await asyncio.sleep(1.0)
            try:
                current_size = os.path.getsize(jsonl_path)
            except OSError:
                continue
            if current_size <= file_pos:
                continue
            try:
                new_lines, new_pos = await asyncio.to_thread(_read_new_lines, jsonl_path, file_pos)
                file_pos = new_pos
            except OSError:
                continue
            for line in new_lines:
                parsed = parse_codex_jsonl_line(line)
                if not parsed:
                    continue
                uuid = parsed.get("uuid")
                if uuid:
                    if uuid in seen_uuids:
                        continue
                    seen_uuids.add(uuid)
                if not await _safe_send({"type": "live_message", "message": parsed}):
                    return

    async def heartbeat():
        nonlocal closed
        while not closed:
            await asyncio.sleep(25.0)
            if not await _safe_send({"type": "ping"}):
                closed = True
                return

    async def pane_watcher():
        nonlocal closed
        if not codex_tmux:
            return
        last_kind = None
        last_activity = None
        last_detail = None
        last_sent = 0.0
        target_pid = int(target.get("pid") or 0)
        while not closed:
            await asyncio.sleep(1.5)
            try:
                # The page shows "running" from these events, as for Claude. The
                # rollout's task events say whether a turn is in progress; live
                # background tasks also keep the indicator active.
                activity, started_at, detail, bg_count, sa_count = await asyncio.to_thread(
                    _codex_activity_full, jsonl_path, session_id, codex_tmux, target_pid
                )
                # Repeat while busy: the page can drop its indicator for unrelated
                # reasons (a reload of history, an intermediate reply) and this
                # puts it back. startedAt lets the page time the turn itself
                # instead of counting from whenever it was opened.
                if activity != last_activity or detail != last_detail or (activity in ("busy", "background") and time.monotonic() - last_sent > 8):
                    last_activity = activity
                    last_detail = detail
                    last_sent = time.monotonic()
                    await _safe_send({"type": "tmux_activity", "activity": activity,
                                      "activeMessage": None, "detail": detail or None,
                                      "backgroundRunning": bg_count,
                                      "subagentRunning": sa_count,
                                      "queuedCount": 0, "elapsed": None,
                                      "startedAt": started_at})
                result = await asyncio.to_thread(check_tmux_waiting, session_id, codex_tmux)
                if result and result.get('waiting'):
                    kind = result.get('kind')
                    choices_key = str(result.get('choices', ''))
                    if kind != last_kind or (kind in ('choice', 'panel') and choices_key != getattr(_safe_send, '_last_choices', '')):
                        last_kind = kind
                        _safe_send._last_choices = choices_key
                        msg = {"type": "waiting_for_input", "kind": kind, "message": result.get('message', ''), "context": result.get('context', '')}
                        if result.get('choices'):
                            msg["choices"] = result['choices']
                        await _safe_send(msg)
                elif last_kind is not None:
                    last_kind = None
                    await _safe_send({"type": "waiting_resolved"})
            except Exception:
                pass

    async def receiver():
        nonlocal closed
        try:
            while True:
                raw = await websocket.receive_text()
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                msg_type = data.get("type")
                if msg_type == "pong":
                    pass
                elif msg_type == "approve" and codex_tmux:
                    reply = data.get("reply", "y")
                    await asyncio.to_thread(_send_codex_approval, codex_tmux, reply)
        except WebSocketDisconnect:
            closed = True
        except Exception:
            closed = True

    receiver_task = asyncio.create_task(receiver())
    watcher_task = asyncio.create_task(file_watcher())
    heartbeat_task = asyncio.create_task(heartbeat())
    pane_task = asyncio.create_task(pane_watcher())

    try:
        done, _ = await asyncio.wait(
            [receiver_task, watcher_task, heartbeat_task, pane_task],
            return_when=asyncio.FIRST_COMPLETED,
        )
    except Exception:
        pass
    finally:
        closed = True
        for task in [receiver_task, watcher_task, heartbeat_task, pane_task]:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass


def _send_codex_approval(tmux_name: str, reply: str):
    """Send approval reply to Codex tmux pane."""
    import time as _time
    if reply.lower() == "escape":
        subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Escape"],
                       capture_output=True, timeout=5)
    else:
        subprocess.run(["tmux", "send-keys", "-t", tmux_name, "-l", reply],
                       capture_output=True, timeout=5)
        _time.sleep(0.15)
        subprocess.run(["tmux", "send-keys", "-t", tmux_name, "Enter"],
                       capture_output=True, timeout=5)
