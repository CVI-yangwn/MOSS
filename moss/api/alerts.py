"""Desktop alert stream for "session finished / needs you" reminders.

`/api/alerts` is a long-lived plain-text stream consumed by the notifier
scripts (`/notify.sh`, `/notify.ps1`) that run on the user's own computer.
One line per alert, fields separated by 0x1e, newlines inside the body by 0x1f:

    kind <RS> link <RS> title <RS> body

`link` is a relative URL (`?session=…&harness=…`) that the notifier appends to
the server address, so clicking the desktop notification opens that session.
"""

import asyncio
import re
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from ..auth import current_user
from ..event_bus import event_bus
from ..services.agents.history import get_agent_history

router = APIRouter()

RS = "\x1e"
US = "\x1f"
ALERT_TYPES = {
    "session.completed": "done",
    "session.waiting": "waiting",
    "orchestrator.review_approved": "done",
    "orchestrator.review_attention": "waiting",
    "orchestrator.delegation_completed": "done",
}
HEARTBEAT_SECONDS = 25
SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "notifier"
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-]+(:\d+)?$|^\[[0-9A-Fa-f:]+\](:\d+)?$")


@router.post("/api/alerts/viewing")
async def alerts_viewing(request: Request):
    """The page reports desktop presence and which session(s) it is showing."""
    user = current_user(request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    ids = body.get("sessionIds") if isinstance(body, dict) else None
    ids = [i for i in ids if isinstance(i, str) and i][:4] if isinstance(ids, list) else []
    harness = str(body.get("harness") or "claude") if isinstance(body, dict) else "claude"
    client_id = str(body.get("clientId") or "").strip()[:120] if isinstance(body, dict) else ""
    desktop_active = body.get("desktopActive") if isinstance(body, dict) and "desktopActive" in body else None
    if desktop_active is not None:
        desktop_active = bool(desktop_active)
    desktop_open = body.get("desktopOpen") if isinstance(body, dict) and "desktopOpen" in body else None
    if desktop_open is not None:
        desktop_open = bool(desktop_open)
    visible = body.get("visible") if isinstance(body, dict) and "visible" in body else None
    if visible is not None:
        visible = bool(visible)
    last_activity_age_sec = body.get("lastActivityAgeSec") if isinstance(body, dict) and "lastActivityAgeSec" in body else None
    from ..services.wechat_notifier import record_viewing
    record_viewing(
        user.user_id,
        ids,
        client_id=client_id,
        desktop_active=desktop_active,
        desktop_open=desktop_open,
        visible=visible,
        last_activity_age_sec=last_activity_age_sec,
        harness=harness,
    )
    if ids:
        await event_bus.publish({"type": "alert.dismiss", "ownerUserId": user.user_id,
                                 "sessionIds": ids, "harness": harness}, record=False)
    return {"ok": True}


def _clean(text: str) -> str:
    return re.sub(r"[\x1e\x1f\t\r]", " ", str(text))


def _line(kind: str, link: str, title: str, body: str) -> str:
    return RS.join([kind, link, _clean(title), _clean(body).replace("\n", US)]) + "\n"


def _visible(event: dict, user) -> bool:
    owner = event.get("ownerUserId")
    return bool(user.is_admin or not owner or owner == user.user_id or owner == "user:shared")


def _first_sentence(text: str) -> str:
    return re.split(r"(?<=[。！？!?])\s*|\n", text.strip(), maxsplit=1)[0][:80]


def _last_reply(history: dict) -> str:
    for message in reversed(history.get("messages") or []):
        if message.get("role") != "assistant" or message.get("isToolOutput"):
            continue
        content = message.get("content")
        if not (isinstance(content, str) and content.strip()):
            parts = message.get("parts") or []
            content = "\n".join(str(p.get("text") or "") for p in parts
                                if isinstance(p, dict) and p.get("type") == "text")
        content = (content or "").strip()
        if content:
            first = re.split(r"(?<=[。！？!?])\s*|\n", content, maxsplit=1)[0]
            return first[:80]
    return ""


def session_link(event: dict) -> str:
    sid = event.get("localSessionId") or event.get("sessionId") or ""
    harness = event.get("harness") or "claude"
    return f"?session={quote(str(sid), safe='')}&harness={quote(str(harness), safe='')}"


def alert_name(event: dict) -> str:
    """Which session the alert is about: project plus tmux window when known.

    Many windows share one project directory, so the directory alone ("society")
    cannot tell the user which one finished.
    """
    base = (event.get("sessionName") or event.get("cwdShort") or event.get("tmuxSession")
            or str(event.get("sessionId", ""))[:8])
    window = str(event.get("tmuxWindowName") or "").strip()
    if window and window != base and window not in str(base):
        return f"{base} · {window}"
    return str(base)


async def alert_text(event: dict) -> tuple[str, str]:
    name = alert_name(event)
    if event.get("type") == "session.waiting":
        what = event.get("waitingLabel") or "需要你确认"
        return f"{name} {what}", "点击回到这个会话"
    if event.get("type") == "orchestrator.review_approved":
        return f"{name} 审查通过", str(event.get("summary") or "监督审查已通过")
    if event.get("type") == "orchestrator.review_attention":
        return f"{name} 审查提出质疑", str(event.get("summary") or "点击查看审查质疑并决定是否发回修复")
    if event.get("type") == "orchestrator.delegation_completed":
        return f"{name} 委派任务完成", str(event.get("summary") or "点击查看委派结果")
    if event.get("outcome") == "error":
        return f"{name} 任务出错", str(event.get("error") or "智能体因错误停止，点击查看")
    body = ""
    if isinstance(event.get("summary"), str) and event["summary"].strip():
        body = _first_sentence(event["summary"])  # the turn's final message, supplied by the monitor
    sid = event.get("localSessionId") or event.get("sessionId")
    if sid and not body:
        try:
            history = await asyncio.to_thread(get_agent_history, sid, 10, 0, event.get("harness") or "claude")
            if history.get("success"):
                body = _last_reply(history)
        except Exception:  # noqa: BLE001 - a missing summary must not drop the alert
            body = ""
    return f"{name} 任务完成", body or "点击回到这个会话"


@router.get("/api/alerts")
async def alerts(request: Request):
    user = current_user(request)
    # Only events from now on: replaying the bus buffer would re-announce old news on every (re)connect.
    queue = await event_bus.subscribe(replay_since=time.time())

    async def stream():
        try:
            yield _line("hello", "", "MOSS 通知器已连接", "会话完成或需要你确认时，会在这里弹出")
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    yield "\n"  # heartbeat; lets the client notice a dead connection
                    continue
                if event.get("type") == "alert.dismiss":
                    if event.get("ownerUserId") == user.user_id:
                        for sid in event.get("sessionIds") or []:
                            yield _line("dismiss", session_link({"localSessionId": sid, "harness": event.get("harness")}), "-", "")
                    continue
                kind = ALERT_TYPES.get(event.get("type"))
                if not kind or not _visible(event, user):
                    continue
                title, body = await alert_text(event)
                yield _line(kind, session_link(event), title, body)
        finally:
            await event_bus.unsubscribe(queue)

    return StreamingResponse(stream(), media_type="text/plain; charset=utf-8",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.get("/notify.sh")
@router.get("/notify.ps1")
async def notifier_script(request: Request):
    host = request.headers.get("host", "")
    if not _HOST_RE.match(host):
        return JSONResponse({"error": "bad host"}, status_code=400)
    name = request.url.path.lstrip("/")
    path = SCRIPTS_DIR / name
    if not path.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    scheme = "https" if request.headers.get("x-forwarded-proto") == "https" else "http"
    from ..access_gate import enabled, load_token
    text = (path.read_text(encoding="utf-8").replace("__BASE__", f"{scheme}://{host}")
            .replace("__TOKEN__", load_token() if enabled() else ""))
    return PlainTextResponse(text, headers={"Cache-Control": "no-store"})
