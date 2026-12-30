"""WeChat mobile push notifications for MOSS session completion & attention alerts.

Subscribes to the in-process ``event_bus`` (the exact same deduplicated stream
used by ``/api/alerts``) and forwards matching alerts to the owner's configured
WeChat push channel:

* ``pushplus``   — PushPlus (https://www.pushplus.plus/send), direct to personal WeChat
* ``serverchan`` — ServerChan Turbo / ServerChan 3, direct to personal WeChat
* ``wecom``      — WeCom group bot webhook (https://qyapi.weixin.qq.com/cgi-bin/webhook/send)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime
from typing import Any

import requests

from ..event_bus import event_bus

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS = ("pushplus", "serverchan", "wecom")
_WECOM_WEBHOOK_PREFIX = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send"
_SERVERCHAN3_RE = re.compile(r"^sctp(\d+)t", re.IGNORECASE)
_VIEWING_TTL_SECONDS = 35.0
_DESKTOP_ACTIVE_WINDOW_SECONDS = 60.0
_ESCALATION_DELAY_SECONDS = 45.0
_MAX_PRESENCE_CLIENTS_PER_OWNER = 32
_MAX_SEEN_EVENTS = 2000
_HTTP_TIMEOUT_SECONDS = 8.0

_HARNESS_LABELS = {
    "claude": "Claude Code",
    "codex": "Codex",
    "agy": "Antigravity",
    "hermes": "Hermes",
}

_LOCK = threading.RLock()
# owner_id -> {client_id: {"ts": float, "expires_at": float, "desktop_open": bool,
#                          "visible": bool, "last_activity_ts": float, "session_ids": set[str]}}
_PRESENCE: dict[str, dict[str, dict[str, Any]]] = {}
_OWNER_LAST_ACTIVITY: dict[str, float] = {}
# owner_id -> set of (loop, asyncio.Event) woken whenever fresh desktop activity arrives
_ACTIVITY_WAITERS: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
_SEEN_EVENTS: "OrderedDict[str, float]" = OrderedDict()
_DELIVERY_STATUS: dict[str, dict[str, Any]] = {}  # owner_id -> {last_sent_at, last_error}


def _config_path() -> str:
    home = os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))
    return os.path.join(home, "wechat_notify.enc")


def _derive_key() -> bytes:
    seed = f"{os.getuid()}:{os.path.expanduser('~')}:moss_wechat_notify_v1"
    return hashlib.sha256(seed.encode()).digest()


def _xor_crypt(data: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


def _redacted(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return value[:4] + "..." + value[-4:]


def _looks_redacted(value: str) -> bool:
    return value == "***" or "..." in value


def _scrub(text: str, secret: str) -> str:
    cleaned = str(text or "")
    if secret and secret in cleaned:
        cleaned = cleaned.replace(secret, "***")
    return cleaned


def _default_owner_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "provider": "pushplus",
        "secret": "",
        "notify_completed": True,
        "notify_waiting": True,
        "only_when_away": False,
        "public_url": "",
    }


def _load_store() -> dict[str, Any]:
    path = _config_path()
    if not os.path.isfile(path):
        return {"owners": {}}
    try:
        with open(path, "rb") as f:
            raw = base64.b64decode(f.read())
        data = json.loads(_xor_crypt(raw, _derive_key()).decode("utf-8"))
        if not isinstance(data, dict):
            return {"owners": {}}
        data.setdefault("owners", {})
        return data
    except Exception:
        return {"owners": {}}


def _save_store(data: dict[str, Any]) -> None:
    path = _config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    plaintext = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    encrypted = _xor_crypt(plaintext, _derive_key())
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as f:
        f.write(base64.b64encode(encrypted))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _normalize_owner_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = _default_owner_config()
    if isinstance(raw, dict):
        provider = str(raw.get("provider") or "pushplus").strip().lower()
        cfg["provider"] = provider if provider in SUPPORTED_PROVIDERS else "pushplus"
        cfg["enabled"] = bool(raw.get("enabled", False))
        cfg["secret"] = str(raw.get("secret") or "").strip()
        cfg["notify_completed"] = bool(raw.get("notify_completed", True))
        cfg["notify_waiting"] = bool(raw.get("notify_waiting", True))
        cfg["only_when_away"] = bool(raw.get("only_when_away", False))
        cfg["public_url"] = str(raw.get("public_url") or "").strip().rstrip("/")
    return cfg


def validate_secret(provider: str, secret: str) -> str | None:
    """Return an error string if the provider/secret combination is invalid."""
    prov = (provider or "").strip().lower()
    if prov not in SUPPORTED_PROVIDERS:
        return f"不支持的推送通道: {provider}"
    sec = (secret or "").strip()
    if not sec:
        return "请填写推送 Token / SendKey / Webhook 地址"
    if prov == "wecom":
        if not sec.startswith(_WECOM_WEBHOOK_PREFIX):
            return f"企业微信机器人地址必须以 {_WECOM_WEBHOOK_PREFIX} 开头"
        if "key=" not in sec:
            return "企业微信机器人地址缺少 key 参数"
    else:
        if any(ch.isspace() for ch in sec):
            return "Token / SendKey 不能包含空格或换行"
    return None


def get_wechat_config(owner_user_id: str, *, include_secret: bool = False) -> dict[str, Any]:
    with _LOCK:
        store = _load_store()
        raw = (store.get("owners") or {}).get(owner_user_id)
        cfg = _normalize_owner_config(raw)
        status = dict(_DELIVERY_STATUS.get(owner_user_id) or {})
    result = {
        "enabled": cfg["enabled"],
        "provider": cfg["provider"],
        "has_secret": bool(cfg["secret"]),
        "secret_preview": _redacted(cfg["secret"]),
        "notify_completed": cfg["notify_completed"],
        "notify_waiting": cfg["notify_waiting"],
        "only_when_away": cfg["only_when_away"],
        "public_url": cfg["public_url"],
        "last_sent_at": status.get("last_sent_at", ""),
        "last_error": status.get("last_error", ""),
    }
    if include_secret:
        result["secret"] = cfg["secret"]
    return result


def set_wechat_config(
    owner_user_id: str,
    *,
    enabled: bool | None = None,
    provider: str | None = None,
    secret: str | None = None,
    clear_secret: bool = False,
    notify_completed: bool | None = None,
    notify_waiting: bool | None = None,
    only_when_away: bool | None = None,
    public_url: str | None = None,
) -> dict[str, Any]:
    with _LOCK:
        store = _load_store()
        owners = store.setdefault("owners", {})
        cfg = _normalize_owner_config(owners.get(owner_user_id))

        if provider is not None:
            prov = provider.strip().lower()
            if prov not in SUPPORTED_PROVIDERS:
                raise ValueError(f"不支持的推送通道: {provider}")
            cfg["provider"] = prov
        if clear_secret:
            cfg["secret"] = ""
        elif secret is not None:
            sec = secret.strip()
            if sec and not _looks_redacted(sec):
                err = validate_secret(cfg["provider"], sec)
                if err:
                    raise ValueError(err)
                cfg["secret"] = sec
        if enabled is not None:
            cfg["enabled"] = bool(enabled)
        if notify_completed is not None:
            cfg["notify_completed"] = bool(notify_completed)
        if notify_waiting is not None:
            cfg["notify_waiting"] = bool(notify_waiting)
        if only_when_away is not None:
            cfg["only_when_away"] = bool(only_when_away)
        if public_url is not None:
            url = public_url.strip().rstrip("/")
            if url and not url.startswith(("http://", "https://")):
                raise ValueError("MOSS 访问地址必须以 http:// 或 https:// 开头")
            cfg["public_url"] = url

        if cfg["enabled"]:
            err = validate_secret(cfg["provider"], cfg["secret"])
            if err:
                raise ValueError(err)

        owners[owner_user_id] = cfg
        _save_store(store)
        if not cfg["enabled"]:
            _DELIVERY_STATUS.pop(owner_user_id, None)
    return get_wechat_config(owner_user_id)


def _wake_activity_waiters(owner_user_id: str) -> None:
    with _LOCK:
        waiters = list(_ACTIVITY_WAITERS.get(owner_user_id) or ())
    for loop, ev in waiters:
        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(ev.set)
        except RuntimeError:
            pass


def record_viewing(
    owner_user_id: str,
    session_ids: list[str],
    *,
    client_id: str = "",
    desktop_active: bool | None = None,
    desktop_open: bool | None = None,
    visible: bool | None = None,
    last_activity_age_sec: float | None = None,
    harness: str = "",
) -> None:
    """Track per-tab desktop presence, real interaction recency, and viewed sessions.

    Each browser tab reports with its own ``client_id`` so hidden/blurred tabs
    or split-chat harnesses never overwrite or clear another active tab.
    """
    if not owner_user_id:
        return
    cleaned = {str(sid) for sid in (session_ids or []) if isinstance(sid, str) and sid}
    cid = str(client_id or "").strip()[:120] or (f"legacy:{harness}" if harness else "legacy")
    now = time.time()

    # Determine whether this tab is an open desktop MOSS tab and when the user last interacted.
    if desktop_open is not None:
        is_open = bool(desktop_open)
    elif desktop_active is not None:
        is_open = bool(desktop_active)
    else:
        is_open = bool(cleaned)

    is_visible = bool(visible) if visible is not None else is_open

    if last_activity_age_sec is not None:
        try:
            age = max(0.0, float(last_activity_age_sec))
        except (TypeError, ValueError):
            age = 0.0
        last_activity_ts = now - age
    elif desktop_active is True or (desktop_active is None and bool(cleaned)):
        last_activity_ts = now
    else:
        last_activity_ts = 0.0

    woke = False
    with _LOCK:
        clients = _PRESENCE.setdefault(owner_user_id, {})
        stale = [
            k for k, v in clients.items()
            if now > float(v.get("expires_at") or (float(v.get("ts") or 0) + _VIEWING_TTL_SECONDS))
        ]
        for k in stale:
            clients.pop(k, None)

        if is_open:
            prev_owner_act = _OWNER_LAST_ACTIVITY.get(owner_user_id, 0.0)
            if last_activity_ts > prev_owner_act + 0.5:
                _OWNER_LAST_ACTIVITY[owner_user_id] = last_activity_ts
                woke = True
            prev_entry = clients.get(cid)
            merged_sessions = set(cleaned)
            if prev_entry and now - float(prev_entry.get("ts") or 0) < 2.0:
                # Merge rapid multi-harness reports from the same tab (split-screen).
                merged_sessions |= set(prev_entry.get("session_ids") or ())
            clients[cid] = {
                "ts": now,
                "expires_at": now + _VIEWING_TTL_SECONDS,
                "desktop_open": True,
                "visible": is_visible,
                "last_activity_ts": last_activity_ts,
                "session_ids": merged_sessions,
            }
            if len(clients) > _MAX_PRESENCE_CLIENTS_PER_OWNER:
                oldest = sorted(clients.items(), key=lambda kv: float(kv[1].get("ts") or 0))
                for k, _ in oldest[: len(clients) - _MAX_PRESENCE_CLIENTS_PER_OWNER]:
                    clients.pop(k, None)
            if is_visible and cleaned:
                woke = True
        else:
            clients.pop(cid, None)
            if not clients:
                _PRESENCE.pop(owner_user_id, None)
            woke = True

    if woke:
        _wake_activity_waiters(owner_user_id)


def _event_session_ids(event: dict[str, Any] | None) -> set[str]:
    if not isinstance(event, dict):
        return set()
    return {
        str(v)
        for v in (event.get("sessionId"), event.get("localSessionId"), event.get("globalSessionId"))
        if isinstance(v, str) and v
    }


def _owner_presence_snapshot(owner_user_id: str, event: dict[str, Any] | None = None) -> dict[str, Any]:
    """Summarize live desktop presence for ``owner_user_id``:

    - ``desktop_open``: at least one live desktop MOSS tab is open.
    - ``active_now``: user interacted with ANY MOSS pane/session within the last
      ``_DESKTOP_ACTIVE_WINDOW_SECONDS`` (60s), OR is actively displaying this
      exact session on a visible desktop tab.
    - ``last_activity_ts``: most recent desktop interaction timestamp.
    """
    if not owner_user_id:
        return {"desktop_open": False, "active_now": False, "last_activity_ts": 0.0}
    now = time.time()
    target_sids = _event_session_ids(event)
    desktop_open = False
    active_now = False
    latest_act = 0.0
    with _LOCK:
        latest_act = _OWNER_LAST_ACTIVITY.get(owner_user_id, 0.0)
        clients = _PRESENCE.get(owner_user_id)
        if not clients:
            return {"desktop_open": False, "active_now": False, "last_activity_ts": latest_act}
        stale = []
        for cid, entry in clients.items():
            expires_at = float(entry.get("expires_at") or (float(entry.get("ts") or 0) + _VIEWING_TTL_SECONDS))
            if now > expires_at:
                stale.append(cid)
                continue
            if not entry.get("desktop_open"):
                continue
            desktop_open = True
            act_ts = float(entry.get("last_activity_ts") or 0.0)
            if act_ts > latest_act:
                latest_act = act_ts
            if act_ts > 0 and (now - act_ts) < _DESKTOP_ACTIVE_WINDOW_SECONDS:
                active_now = True
            if entry.get("visible") and target_sids and (target_sids & set(entry.get("session_ids") or ())):
                active_now = True
        for cid in stale:
            clients.pop(cid, None)
        if not clients:
            _PRESENCE.pop(owner_user_id, None)
    return {
        "desktop_open": desktop_open,
        "active_now": active_now,
        "last_activity_ts": latest_act,
    }


def is_owner_viewing(owner_user_id: str, event: dict[str, Any] | None = None) -> bool:
    """Return True if the owner is actively using desktop MOSS right now."""
    return bool(_owner_presence_snapshot(owner_user_id, event)["active_now"])


def _serverchan_url(sendkey: str) -> str:
    match = _SERVERCHAN3_RE.match(sendkey)
    if match:
        uid = match.group(1)
        return f"https://{uid}.push.ft07.com/send/{sendkey}.send"
    return f"https://sctapi.ftqq.com/{sendkey}.send"


def send_wechat_message(provider: str, secret: str, title: str, markdown_body: str) -> dict[str, Any]:
    """Send a single WeChat notification synchronously; returns {ok, error?}."""
    prov = (provider or "").strip().lower()
    sec = (secret or "").strip()
    err = validate_secret(prov, sec)
    if err:
        return {"ok": False, "error": err}

    safe_title = (title or "MOSS 通知").strip()[:100]
    safe_body = (markdown_body or safe_title).strip()[:4000]

    try:
        if prov == "pushplus":
            resp = requests.post(
                "https://www.pushplus.plus/send",
                json={
                    "token": sec,
                    "title": safe_title,
                    "content": safe_body,
                    "template": "markdown",
                },
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
            data = _safe_json(resp)
            if resp.status_code == 200 and data.get("code") == 200:
                return {"ok": True}
            msg = data.get("msg") or f"HTTP {resp.status_code}"
            return {"ok": False, "error": _scrub(f"PushPlus 发送失败: {msg}", sec)}

        if prov == "serverchan":
            resp = requests.post(
                _serverchan_url(sec),
                json={"title": safe_title, "desp": safe_body},
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
            data = _safe_json(resp)
            if resp.status_code == 200 and data.get("code") == 0:
                return {"ok": True}
            msg = data.get("message") or data.get("info") or f"HTTP {resp.status_code}"
            return {"ok": False, "error": _scrub(f"Server酱发送失败: {msg}", sec)}

        if prov == "wecom":
            content = f"### {safe_title}\n{safe_body}"
            resp = requests.post(
                sec,
                json={"msgtype": "markdown", "markdown": {"content": content}},
                timeout=_HTTP_TIMEOUT_SECONDS,
            )
            data = _safe_json(resp)
            if resp.status_code == 200 and data.get("errcode") == 0:
                return {"ok": True}
            msg = data.get("errmsg") or f"HTTP {resp.status_code}"
            return {"ok": False, "error": _scrub(f"企业微信机器人发送失败: {msg}", sec)}

        return {"ok": False, "error": f"不支持的推送通道: {prov}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _scrub(f"网络请求失败: {exc}", sec)}


def _safe_json(resp: requests.Response) -> dict[str, Any]:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _format_event_markdown(event: dict[str, Any], body: str, public_url: str, link: str) -> str:
    harness_raw = str(event.get("harness") or "claude").lower()
    harness_label = _HARNESS_LABELS.get(harness_raw, harness_raw)
    now_str = datetime.now().strftime("%H:%M:%S")
    lines = []
    if body:
        lines.append(body)
        lines.append("")
    meta = [f"**工具**: {harness_label}"]
    window = str(event.get("tmuxWindowName") or event.get("tmuxSession") or "").strip()
    if window:
        meta.append(f"**窗口**: `{window}`")
    meta.append(f"**时间**: {now_str}")
    lines.append(" · ".join(meta))
    if public_url and link:
        full_url = f"{public_url.rstrip('/')}/{link.lstrip('/')}"
        lines.append(f"\n[点击打开对应会话]({full_url})")
    return "\n".join(lines)


def _target_owners_for_event(event: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    event_owner = str(event.get("ownerUserId") or "").strip()
    with _LOCK:
        store = _load_store()
        owners = store.get("owners") or {}
        targets: list[tuple[str, dict[str, Any]]] = []
        for owner_id, raw in owners.items():
            cfg = _normalize_owner_config(raw)
            if not cfg["enabled"] or not cfg["secret"]:
                continue
            if event_owner and event_owner != "user:shared" and owner_id != event_owner:
                continue
            targets.append((owner_id, cfg))
    return targets


def _mark_seen(owner_id: str, event_id: str) -> bool:
    """Return True if this (owner_id, event_id) has not been dispatched yet."""
    if not event_id:
        return True
    key = f"{owner_id}:{event_id}"
    with _LOCK:
        if key in _SEEN_EVENTS:
            return False
        _SEEN_EVENTS[key] = time.time()
        while len(_SEEN_EVENTS) > _MAX_SEEN_EVENTS:
            _SEEN_EVENTS.popitem(last=False)
    return True


def _record_delivery(owner_id: str, result: dict[str, Any]) -> None:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _LOCK:
        status = _DELIVERY_STATUS.setdefault(owner_id, {})
        if result.get("ok"):
            status["last_sent_at"] = now_str
            status["last_error"] = ""
        else:
            status["last_error"] = str(result.get("error") or "发送失败")


async def _wait_for_escalation(owner_id: str, event: dict[str, Any], delay_sec: float) -> bool:
    """Wait up to ``delay_sec`` before escalating to WeChat.

    Returns True if the alert should still be sent (user stayed inactive in MOSS),
    or False if any new MOSS desktop activity or session view cancelled it.
    """
    started_at = time.time()
    deadline = started_at + max(0.0, delay_sec)
    loop = asyncio.get_running_loop()
    wake_ev = asyncio.Event()
    token = (loop, wake_ev)
    with _LOCK:
        _ACTIVITY_WAITERS.setdefault(owner_id, set()).add(token)
    try:
        while True:
            snap = _owner_presence_snapshot(owner_id, event)
            if snap["active_now"] or snap["last_activity_ts"] > started_at:
                return False
            if not snap["desktop_open"]:
                return True
            remaining = deadline - time.time()
            if remaining <= 0:
                return True
            wake_ev.clear()
            try:
                await asyncio.wait_for(wake_ev.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                snap = _owner_presence_snapshot(owner_id, event)
                return not (snap["active_now"] or snap["last_activity_ts"] > started_at)
    finally:
        with _LOCK:
            waiters = _ACTIVITY_WAITERS.get(owner_id)
            if waiters:
                waiters.discard(token)
                if not waiters:
                    _ACTIVITY_WAITERS.pop(owner_id, None)


async def _deliver_one(owner_id: str, cfg: dict[str, Any], event: dict[str, Any], title: str, body: str, link: str) -> int:
    md_body = _format_event_markdown(event, body, cfg["public_url"], link)
    result = await asyncio.to_thread(
        send_wechat_message,
        cfg["provider"],
        cfg["secret"],
        title,
        md_body,
    )
    _record_delivery(owner_id, result)
    if result.get("ok"):
        logger.info("WeChat alert sent: owner=%s provider=%s type=%s", owner_id, cfg["provider"], event.get("type"))
        return 1
    logger.warning("WeChat alert failed: owner=%s provider=%s error=%s", owner_id, cfg["provider"], result.get("error"))
    return 0


async def dispatch_event(event: dict[str, Any]) -> int:
    """Forward one event_bus event to all eligible WeChat-configured owners.

    When ``only_when_away`` is enabled:
    - Owner actively using MOSS (any session/split pane within 60s, or viewing this
      session on a visible tab) -> suppress immediately.
    - No desktop MOSS tab open at all -> send immediately (0s delay).
    - Desktop MOSS tab open but idle/background -> wait 45s; cancel if ANY MOSS
      activity happens in that window, otherwise escalate to WeChat.
    """
    from ..api.alerts import ALERT_TYPES, alert_text, session_link

    kind = ALERT_TYPES.get(str(event.get("type") or ""))
    if not kind:
        return 0

    targets = _target_owners_for_event(event)
    if not targets:
        return 0

    immediate: list[tuple[str, dict[str, Any]]] = []
    delayed: list[tuple[str, dict[str, Any]]] = []
    event_id = str(event.get("id") or "")
    for owner_id, cfg in targets:
        if kind == "done" and not cfg["notify_completed"]:
            continue
        if kind == "waiting" and not cfg["notify_waiting"]:
            continue
        if cfg["only_when_away"]:
            snap = _owner_presence_snapshot(owner_id, event)
            if snap["active_now"]:
                logger.info("WeChat alert suppressed (desktop active): owner=%s type=%s", owner_id, event.get("type"))
                continue
            if snap["desktop_open"] and _ESCALATION_DELAY_SECONDS > 0:
                if not _mark_seen(owner_id, event_id):
                    continue
                delayed.append((owner_id, cfg))
                continue
        if not _mark_seen(owner_id, event_id):
            continue
        immediate.append((owner_id, cfg))

    if not immediate and not delayed:
        return 0

    title, body = await alert_text(event)
    link = session_link(event)

    sent = 0
    for owner_id, cfg in immediate:
        sent += await _deliver_one(owner_id, cfg, event, title, body, link)

    if delayed:
        async def _escalate(owner_id: str) -> int:
            should_send = await _wait_for_escalation(owner_id, event, _ESCALATION_DELAY_SECONDS)
            if not should_send:
                logger.info(
                    "WeChat alert cancelled during %ds escalation (desktop activity): owner=%s type=%s",
                    int(_ESCALATION_DELAY_SECONDS), owner_id, event.get("type"),
                )
                return 0
            latest_cfg = get_wechat_config(owner_id, include_secret=True)
            if not latest_cfg.get("enabled") or not latest_cfg.get("secret"):
                return 0
            return await _deliver_one(owner_id, latest_cfg, event, title, body, link)

        results = await asyncio.gather(*(_escalate(owner_id) for owner_id, _ in delayed))
        sent += sum(results)

    return sent


async def wechat_notify_loop() -> None:
    """Background loop forwarding event_bus alerts to configured WeChat channels."""
    queue = await event_bus.subscribe(replay_since=time.time())
    in_flight: set[asyncio.Task] = set()
    try:
        while True:
            event = await queue.get()
            task = asyncio.create_task(dispatch_event(event))
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)
    finally:
        await event_bus.unsubscribe(queue)
        for task in list(in_flight):
            task.cancel()
        if in_flight:
            await asyncio.gather(*in_flight, return_exceptions=True)


def reset_for_tests() -> None:
    with _LOCK:
        _PRESENCE.clear()
        _OWNER_LAST_ACTIVITY.clear()
        _ACTIVITY_WAITERS.clear()
        _SEEN_EVENTS.clear()
        _DELIVERY_STATUS.clear()
