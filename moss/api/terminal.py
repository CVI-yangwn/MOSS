"""Reverse proxy for ttyd — serves /terminal/* through MOSS."""

import asyncio
import logging
import re
import threading
import time

import httpx
from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ..auth import current_user
from ..ownership import can_read_session, can_write_session
from ..services.agents.discovery import get_agent_session

router = APIRouter()

_TARGET_CACHE_LOCK = threading.Lock()
_TARGET_CACHE: dict[tuple[str, str, str, str, bool], tuple[float, str]] = {}
_TARGET_CACHE_TTL = 15.0

TTYD_HTTP = "http://127.0.0.1:7681/terminal"
TTYD_WS = "ws://127.0.0.1:7681/terminal/ws"
_MOBILE_TERMINAL_HTML = """<!doctype html>
<html><head><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover"><meta name="theme-color" content="#0c0c0c"><title>MOSS Remote</title>
<style>
*{box-sizing:border-box}html,body{margin:0;width:100%;height:100%;height:100dvh;overflow:hidden;background:#0c0c0c;color:#d4d4d4;font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,"Liberation Mono",monospace}body{display:grid;grid-template-rows:auto minmax(0,1fr) auto;padding-top:env(safe-area-inset-top);padding-bottom:env(safe-area-inset-bottom)}
.topbar{height:36px;display:flex;align-items:center;gap:8px;padding:0 9px;border-bottom:1px solid #292929;background:#171717;font:11px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:#aaa}.dot{width:7px;height:7px;border-radius:50%;background:#d9a441;box-shadow:0 0 0 2px #493a1e}.dot.on{background:#5dc36a;box-shadow:0 0 0 2px #1d4925}.title{color:#eee;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.status{margin-left:auto;white-space:nowrap}.zoom{border:0;background:transparent;color:#aaa;padding:6px;font:600 15px sans-serif}
.viewport{position:relative;min-height:0;overflow:auto;background:#0c0c0c;overscroll-behavior:contain;-webkit-overflow-scrolling:touch;touch-action:pan-x pan-y pinch-zoom}.screen{display:inline-block;min-width:100%;margin:0;padding:6px 7px 12px;white-space:pre;word-break:normal;overflow-wrap:normal;font-size:var(--term-size,11px);line-height:1.24;font-variant-ligatures:none;tab-size:8;color:#d4d4d4;background:#0c0c0c}
.controls{border-top:1px solid #2a2a2a;background:#171717;padding:6px 7px max(7px,env(safe-area-inset-bottom));display:grid;gap:6px}.keys{display:flex;gap:5px;overflow-x:auto;scrollbar-width:none}.keys::-webkit-scrollbar{display:none}button.key{flex:0 0 auto;min-width:42px;height:32px;border:1px solid #383838;border-radius:5px;background:#252525;color:#d0d0d0;padding:0 9px;font:12px ui-monospace,monospace}.composer{display:flex;gap:6px}#cmd{flex:1;min-width:0;height:39px;border:1px solid #3d3d3d;border-radius:6px;outline:none;background:#0f0f0f;color:#f2f2f2;padding:0 10px;font:16px ui-monospace,monospace}#cmd:focus{border-color:#727272}.send{height:39px;border:0;border-radius:6px;background:#2f7d45;color:#fff;padding:0 15px;font-weight:650}.error .dot{background:#e05252;box-shadow:0 0 0 2px #522020}
</style></head>
<body><header class="topbar"><span class="dot"></span><span class="title">Remote tmux</span><span class="status">Connecting…</span><button class="zoom" data-zoom="-1">−</button><button class="zoom" data-zoom="1">+</button></header><main class="viewport"><pre class="screen">Loading tmux screen…</pre></main><footer class="controls"><div class="keys"><button class="key" data-input="/">/</button><button class="key" data-key="Escape">Esc</button><button class="key" data-key="Tab">Tab</button><button class="key" data-key="Up">↑</button><button class="key" data-key="Down">↓</button><button class="key" data-key="Left">←</button><button class="key" data-key="Right">→</button><button class="key" data-key="BSpace">⌫</button><button class="key" data-key="Space">Space</button><button class="key" data-key="C-c">Ctrl-C</button><button class="key" data-key="C-b">C-b</button><button class="key" data-bb="1">C-b×2</button><button class="key" data-key="C-l">Ctrl-L</button><button class="key" data-key="Enter">Enter</button></div><form class="composer"><input id="cmd" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" enterkeyhint="send" placeholder="Send input to tmux…"><button class="send">Send</button></form></footer>
<script>
const q=new URLSearchParams(location.search),sid=q.get('session')||'',mode=q.get('mode')||'remote',win=q.get('window')?'&window='+encodeURIComponent(q.get('window')):'',view=document.querySelector('.viewport'),screen=document.querySelector('.screen'),status=document.querySelector('.status'),head=document.querySelector('.topbar'),cmd=document.querySelector('#cmd'),title=document.querySelector('.title');
const base=['#0c0c0c','#c74e39','#4fae5b','#d7a941','#4e8bd4','#b36ac8','#46a7ad','#d4d4d4'],bright=['#666','#f26a5a','#72d17d','#f2cb65','#73aaf0','#d990e8','#69cbd0','#fff'];
function esc(s){return s.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}function xterm(n){if(n<8)return base[n];if(n<16)return bright[n-8];if(n<232){n-=16;const v=[0,95,135,175,215,255],r=v[(n/36)|0],g=v[((n%36)/6)|0],b=v[n%6];return `rgb(${r},${g},${b})`}const v=8+(n-232)*10;return `rgb(${v},${v},${v})`}
function ansi(raw){let out='',style={fg:'',bg:'',bold:false,dim:false,italic:false,under:false,rev:false},last=0,re=/\\x1b\\[([0-9;]*)m/g,m;const emit=t=>{if(!t)return;let fg=style.rev?style.bg:style.fg,bg=style.rev?style.fg:style.bg,css=[fg&&`color:${fg}`,bg&&`background:${bg}`,style.bold&&'font-weight:700',style.dim&&'opacity:.65',style.italic&&'font-style:italic',style.under&&'text-decoration:underline'].filter(Boolean).join(';');out+=css?`<span style="${css}">${esc(t)}</span>`:esc(t)};while((m=re.exec(raw))){emit(raw.slice(last,m.index));let a=(m[1]||'0').split(';').map(Number);for(let i=0;i<a.length;i++){let c=a[i];if(c===0)style={fg:'',bg:'',bold:false,dim:false,italic:false,under:false,rev:false};else if(c===1)style.bold=true;else if(c===2)style.dim=true;else if(c===3)style.italic=true;else if(c===4)style.under=true;else if(c===7)style.rev=true;else if(c===22)style.bold=style.dim=false;else if(c===23)style.italic=false;else if(c===24)style.under=false;else if(c===27)style.rev=false;else if(c===39)style.fg='';else if(c===49)style.bg='';else if(c>=30&&c<=37)style.fg=base[c-30];else if(c>=40&&c<=47)style.bg=base[c-40];else if(c>=90&&c<=97)style.fg=bright[c-90];else if(c>=100&&c<=107)style.bg=bright[c-100];else if((c===38||c===48)&&a[i+1]===5){style[c===38?'fg':'bg']=xterm(a[i+2]||0);i+=2}else if((c===38||c===48)&&a[i+1]===2){style[c===38?'fg':'bg']=`rgb(${a[i+2]||0},${a[i+3]||0},${a[i+4]||0})`;i+=4}}last=re.lastIndex}emit(raw.slice(last));return out}
let busy=false,timer=0,lastContent='',activeUntil=0,idleDelay=700,size=Number(localStorage.getItem('moss_mobile_term_size')||11);function setSize(n){size=Math.max(8,Math.min(18,n));screen.style.setProperty('--term-size',size+'px');localStorage.setItem('moss_mobile_term_size',size)}setSize(size);function schedule(ms){clearTimeout(timer);timer=setTimeout(poll,ms)}
async function poll(){if(busy)return schedule(60);if(document.hidden)return schedule(2000);busy=true;const follow=view.scrollHeight-view.scrollTop-view.clientHeight<42;let changed=false;try{const r=await fetch('/terminal/mobile/capture?session='+encodeURIComponent(sid)+'&mode='+encodeURIComponent(mode)+win+'&harness='+encodeURIComponent(q.get('harness')||'')+'&lines=70',{cache:'no-store'}),d=await r.json();if(!r.ok||!d.success)throw Error(d.error||r.status);const next=d.content||'';changed=next!==lastContent;if(changed){lastContent=next;screen.innerHTML=ansi(next)}title.textContent=d.name||'Remote tmux';status.textContent='LIVE · '+new Date().toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'});head.classList.remove('error');head.querySelector('.dot').classList.add('on');if(changed&&follow)view.scrollTop=view.scrollHeight;idleDelay=changed?120:Math.min(900,Math.round(idleDelay*1.35))}catch(e){status.textContent='OFFLINE · '+e.message;head.classList.add('error');idleDelay=1200}finally{busy=false;schedule(Date.now()<activeUntil?110:idleDelay)}}
async function send(text,keys,enter=false){activeUntil=Date.now()+3000;status.textContent='SENDING…';const r=await fetch('/terminal/mobile/input?session='+encodeURIComponent(sid)+'&mode='+encodeURIComponent(mode)+win+'&harness='+encodeURIComponent(q.get('harness')||''),{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(keys?{keys}:{text,enter})});if(!r.ok)status.textContent='SEND FAILED · '+r.status;else{idleDelay=80;schedule(20)}}
document.querySelector('form').onsubmit=e=>{e.preventDefault();const v=cmd.value;if(v){send(v,null,true);cmd.value='';cmd.focus()}};document.querySelectorAll('[data-key]').forEach(b=>b.onclick=()=>send('',[b.dataset.key]));document.querySelectorAll('[data-bb]').forEach(b=>b.onclick=()=>{send('',['C-b']);setTimeout(()=>send('',['C-b']),300)});document.querySelectorAll('[data-input]').forEach(b=>b.onclick=()=>send(b.dataset.input,null,false));document.querySelectorAll('[data-zoom]').forEach(b=>b.onclick=()=>setSize(size+Number(b.dataset.zoom)));poll();addEventListener('visibilitychange',()=>{if(!document.hidden){activeUntil=Date.now()+1500;schedule(0)}});
</script></body></html>"""
_TMUX_NAME_RE = r"^[A-Za-z0-9_.:-]{1,128}$"


def _terminal_target(request: Request, *, write: bool = False) -> tuple[str, ...]:
    """Return fixed wrapper arguments for an authorized terminal mode.

    Shell mode is open to any visitor: user isolation here is a convenience
    (so you don't see other people's views), not a security boundary. Remote
    mode resolves a readable MOSS session to its server-side tmux target; the
    pane name is metadata, never client input.
    """
    import re

    raw = (request.query_params.get("session") or "").strip()
    mode = (request.query_params.get("mode") or "remote").strip()
    harness = (request.query_params.get("harness") or "").strip()
    # ttyd fetches /terminal/token without copying the page query string. Its
    # same-origin Referer still identifies the authorized MOSS terminal page.
    if not raw and "mode" not in request.query_params:
        from urllib.parse import parse_qs, urlsplit
        referer = request.headers.get("referer", "")
        try:
            parsed = urlsplit(referer)
            expected_host = request.headers.get("host", "")
            if parsed.netloc == expected_host and parsed.path.rstrip("/") == "/terminal":
                params = parse_qs(parsed.query)
                raw = (params.get("session", [""])[0] or "").strip()
                mode = (params.get("mode", ["remote"])[0] or "remote").strip()
                harness = (params.get("harness", [""])[0] or "").strip()
                if mode == "tmux":
                    raw = ""
        except (TypeError, ValueError):
            raw = ""
    if not harness and raw.startswith("tmux:agy:"):
        harness = "agy"
    elif not harness and raw.startswith("tmux:hermes:"):
        harness = "hermes"
    user = current_user(request)
    if mode == "shell":
        return ("--shell",)
    if mode == "tmux":
        return _raw_tmux_target(request, user, raw)
    if mode != "remote" or not raw or len(raw) > 256:
        return ()
    meta = {"harness": harness} if harness in {"agy", "hermes"} else get_agent_session(raw)
    if not meta:
        if not re.fullmatch(_TMUX_NAME_RE, raw):
            return ()
        tmux_name = raw.removeprefix("tmux:")
        meta = get_agent_session(f"tmux:{tmux_name}")
    if harness == "agy" or meta and (meta.get("harness") or meta.get("kind")) == "agy":
        cached_meta = get_agent_session(raw, "agy")
        if cached_meta and (can_write_session(cached_meta, user) if write else can_read_session(cached_meta, user)):
            pane = str(cached_meta.get("tmuxPaneId") or "")
            if re.fullmatch(r"%\d+", pane):
                return ("--tmux-pane", pane)
        from ..agent_bridge.agy import AgyHarness
        live = AgyHarness()._live_session(raw)
        meta = live.public() if live else None
        if not meta or not (can_write_session(meta, user) if write else can_read_session(meta, user)):
            return ()
        pane = str(meta.get("tmuxPaneId") or "")
        return ("--tmux-pane", pane) if re.fullmatch(r"%\d+", pane) else ()
    if harness == "hermes" or meta and (meta.get("harness") or meta.get("kind")) == "hermes":
        cached_meta = get_agent_session(raw, "hermes")
        if cached_meta and (can_write_session(cached_meta, user) if write else can_read_session(cached_meta, user)):
            pane = str(cached_meta.get("tmuxPaneId") or "")
            if re.fullmatch(r"%\d+", pane):
                return ("--tmux-pane", pane)
        from ..agent_bridge.hermes import HermesHarness
        live = HermesHarness()._live_session(raw)
        meta = live.public() if live else None
        if not meta or not (can_write_session(meta, user) if write else can_read_session(meta, user)):
            return ()
        pane = str(meta.get("tmuxPaneId") or "")
        return ("--tmux-pane", pane) if re.fullmatch(r"%\d+", pane) else ()
    if not meta or not (can_write_session(meta, user) if write else can_read_session(meta, user)):
        return ()
    tmux_name = str(meta.get("tmuxSession") or meta.get("tmuxName") or "").strip()
    if not re.fullmatch(_TMUX_NAME_RE, tmux_name):
        return ()
    return ("--tmux", tmux_name)


def _raw_tmux_target(request: Request, user, raw: str) -> tuple[str, ...]:
    """Attach to a plain tmux session/window chosen from the sidebar tmux tree.

    Single-user deployment: any existing tmux session is attachable; only the
    name/window syntax is validated.
    """
    import re
    from urllib.parse import parse_qs, urlsplit

    window = (request.query_params.get("window") or "").strip()
    if not raw:
        # ttyd's token request only carries the Referer.
        try:
            parsed = urlsplit(request.headers.get("referer", ""))
            params = parse_qs(parsed.query)
            raw = (params.get("session", [""])[0] or "").strip()
            window = (params.get("window", [""])[0] or "").strip()
        except (TypeError, ValueError):
            return ()
    name = raw.removeprefix("tmux:")
    if not re.fullmatch(r"^[A-Za-z0-9_.-]{1,128}$", name):
        return ()
    if window and not window.isdigit():
        return ()
    return ("--tmux-window", name, window) if window else ("--tmux", name)


def _ensure_mobile_shell(request: Request) -> str | None:
    """Return a per-user tmux-backed login shell for the mobile keyboard page.

    Desktop shell mode runs an ephemeral `bash -l` straight through ttyd, but the
    mobile keyboard page drives tmux capture-pane/send-keys, which needs a named
    target. Shell mode is open to any visitor (user isolation here is convenience,
    not a security boundary), so the session name is derived from the requester's
    own identity — never from client input — and reused across reconnects.
    """
    import re
    import subprocess

    user = current_user(request)
    uid = re.sub(r"[^A-Za-z0-9_-]", "_", (user.user_id or "anon"))[:80] or "anon"
    name = f"moss-shell-{uid}"
    if not re.fullmatch(_TMUX_NAME_RE, name):
        return None
    has = subprocess.run(["tmux", "has-session", "-t", f"={name}"],
                         capture_output=True, timeout=5)
    if has.returncode != 0:
        created = subprocess.run(
            ["tmux", "new-session", "-d", "-s", name, "-x", "110", "-y", "40", "bash", "-l"],
            capture_output=True, text=True, timeout=5,
        )
        if created.returncode != 0:
            return None
    return name


def _mobile_tmux_name(request: Request, *, write: bool = False) -> str | None:
    """Resolve the mobile keyboard page to one tmux session name (remote or shell)."""
    mode = (request.query_params.get("mode") or "remote").strip()
    if mode == "shell":
        return _ensure_mobile_shell(request)
    args = _terminal_target(request, write=write)
    if args and args[0] in ("--tmux", "--tmux-pane"):
        return args[1]
    if args and args[0] == "--tmux-window":
        return f"{args[1]}:{args[2]}"
    return None


def _target_cache_key(request: Request, *, write: bool) -> tuple[str, str, str, str, bool]:
    user = current_user(request)
    mode = (request.query_params.get("mode") or "remote").strip()
    harness = (request.query_params.get("harness") or "").strip()
    raw = (request.query_params.get("session") or "").strip()
    window = (request.query_params.get("window") or "").strip()
    return (user.user_id, mode, harness, f"{raw}|{window}", bool(write))


def _resolve_mobile_target_cached(request: Request, *, write: bool = False, refresh: bool = False) -> str | None:
    """Resolve and cache the exact tmux pane target per (user, session, write).

    Avoids rescanning /proc + tmux + SQLite (400-2000ms for AGY/Hermes) on every
    keystroke and panel poll while keeping per-user read/write checks intact.
    """
    key = _target_cache_key(request, write=write)
    now = time.monotonic()
    if not refresh:
        with _TARGET_CACHE_LOCK:
            hit = _TARGET_CACHE.get(key)
            if hit and now - hit[0] < _TARGET_CACHE_TTL:
                return hit[1]
    name = _mobile_tmux_name(request, write=write)
    if not name:
        with _TARGET_CACHE_LOCK:
            _TARGET_CACHE.pop(key, None)
        return None
    target = name if re.fullmatch(r"%\d+", name) else _resolve_tmux_pane(name)
    if not target:
        with _TARGET_CACHE_LOCK:
            _TARGET_CACHE.pop(key, None)
        return None
    with _TARGET_CACHE_LOCK:
        if len(_TARGET_CACHE) > 256:
            _TARGET_CACHE.clear()
        _TARGET_CACHE[key] = (now, target)
    return target


def _evict_mobile_target(request: Request, *, write: bool = False) -> None:
    key = _target_cache_key(request, write=write)
    with _TARGET_CACHE_LOCK:
        _TARGET_CACHE.pop(key, None)


def _capture_tmux_pane(target: str, lines: int) -> tuple[bool, str, str]:
    import subprocess
    count = max(1, min(int(lines or 120), 300))
    result = subprocess.run(
        ["tmux", "capture-pane", "-epJt", target, "-S", f"-{count}"],
        capture_output=True, text=True, timeout=5,
    )
    if result.returncode:
        return False, "", result.stderr or "capture failed"
    return True, result.stdout, ""


@router.get("/terminal/mobile", response_class=HTMLResponse)
async def mobile_terminal_page(request: Request):
    """HTTP-only fallback for mobile paths that cannot establish ttyd WS."""
    if not await asyncio.to_thread(_mobile_tmux_name, request):
        return Response(content="Remote session required", status_code=403)
    return HTMLResponse(_MOBILE_TERMINAL_HTML)


def _resolve_tmux_pane(name: str) -> str | None:
    """Resolve a session or pane-qualified target to one exact pane."""
    import subprocess
    if re.fullmatch(r"%\d+", name):
        result = subprocess.run(["tmux", "display-message", "-p", "-t", name, "#{pane_id}"],
                                capture_output=True, text=True, timeout=5)
        return name if result.returncode == 0 and result.stdout.strip() == name else None
    result = subprocess.run(
        ["tmux", "list-panes", "-t", f"={name}", "-F", "#{session_name}:#{window_index}.#{pane_index}"],
        capture_output=True, text=True, timeout=5,
    )
    targets = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if result.returncode != 0 or len(targets) != 1:
        return None
    return targets[0] if re.fullmatch(_TMUX_NAME_RE, targets[0]) else None


@router.get("/terminal/mobile/capture")
async def mobile_terminal_capture(request: Request, lines: int = 120):
    shell_mode = (request.query_params.get("mode") or "remote").strip() == "shell"
    target = await asyncio.to_thread(_resolve_mobile_target_cached, request, write=False)
    if not target:
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    ok, stdout, err = await asyncio.to_thread(_capture_tmux_pane, target, lines)
    if not ok:
        # Stale cached pane (e.g., window recreated): evict and retry once.
        target = await asyncio.to_thread(_resolve_mobile_target_cached, request, write=False, refresh=True)
        if not target:
            return JSONResponse({"success": False, "error": "Tmux pane not found"}, status_code=404)
        ok, stdout, err = await asyncio.to_thread(_capture_tmux_pane, target, lines)
        if not ok:
            return JSONResponse({"success": False, "error": err}, status_code=400)
    display = "Login shell" if shell_mode else target
    return JSONResponse({"success": True, "content": stdout, "name": display})


@router.post("/terminal/mobile/input")
async def mobile_terminal_input(request: Request):
    import subprocess
    target = await asyncio.to_thread(_resolve_mobile_target_cached, request, write=True)
    if not target:
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    body = await request.json()
    keys = body.get("keys")
    allowed = {"Escape", "Tab", "Up", "Down", "Left", "Right", "Enter", "BSpace", "Space", "C-b", "C-c", "C-l", "C-u", "C-g", "Home", "End", "PageUp", "PageDown", "C-Home", "C-End", "F2", "F4"}

    def _build_commands(tgt: str) -> list[list[str]] | JSONResponse:
        if isinstance(keys, list):
            if not keys or any(k not in allowed for k in keys):
                return JSONResponse({"success": False, "error": "Key not allowed"}, status_code=400)
            # Single tmux invocation sends all keys in order without N process spawns.
            return [["tmux", "send-keys", "-t", tgt, *keys]]
        text = body.get("text", "")
        if not isinstance(text, str) or not text or len(text) > 8192:
            return JSONResponse({"success": False, "error": "Empty or oversized text"}, status_code=400)
        cmds = [["tmux", "send-keys", "-t", tgt, "-l", "--", text]]
        if body.get("enter") is True:
            cmds.append(["tmux", "send-keys", "-t", tgt, "Enter"])
        return cmds

    def _run_commands(cmds: list[list[str]]) -> tuple[bool, str]:
        for command in cmds:
            res = subprocess.run(command, capture_output=True, text=True, timeout=5)
            if res.returncode:
                return False, res.stderr or "send failed"
        return True, ""

    commands = _build_commands(target)
    if isinstance(commands, JSONResponse):
        return commands
    ok, err = await asyncio.to_thread(_run_commands, commands)
    if not ok:
        target = await asyncio.to_thread(_resolve_mobile_target_cached, request, write=True, refresh=True)
        if not target:
            return JSONResponse({"success": False, "error": "Tmux pane not found"}, status_code=404)
        commands = _build_commands(target)
        if isinstance(commands, JSONResponse):
            return commands
        ok, err = await asyncio.to_thread(_run_commands, commands)
        if not ok:
            return JSONResponse({"success": False, "error": err}, status_code=400)

    payload: dict = {"success": True, "target": target}
    if body.get("capture"):
        # Short settle wait lets the TUI repaint before capturing in the same round-trip.
        delay_ms = max(0, min(int(body.get("captureDelayMs", 40) or 40), 250))
        if delay_ms:
            await asyncio.sleep(delay_ms / 1000.0)
        cap_lines = int(body.get("captureLines", 1) or 1)
        cap_ok, stdout, _ = await asyncio.to_thread(_capture_tmux_pane, target, cap_lines)
        if cap_ok:
            payload["content"] = stdout
    return JSONResponse(payload)


@router.websocket("/terminal/ws")
async def proxy_ttyd_ws(ws: WebSocket):
    # ttyd receives the target through the query string and its launcher attaches
    # only to a validated existing tmux session. The HTTP page is authenticated
    # before the browser opens this socket, so reject unauthenticated direct WS use.
    from urllib.parse import quote

    args = _terminal_target(ws)
    if not args:
        await ws.close(code=1008)
        return
    await ws.accept(subprotocol="tty")
    import websockets

    try:
        upstream_query = "&".join(f"arg={quote(arg)}" for arg in args)
        async with websockets.connect(
            f"{TTYD_WS}?{upstream_query}",
            subprotocols=["tty"],
            origin="http://127.0.0.1:7681",
            max_size=2**20,
            open_timeout=10,
        ) as upstream:
            async def client_to_upstream():
                try:
                    while True:
                        msg = await ws.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if "bytes" in msg:
                            await upstream.send(msg["bytes"])
                        elif "text" in msg:
                            await upstream.send(msg["text"])
                except (WebSocketDisconnect, RuntimeError):
                    pass

            async def upstream_to_client():
                try:
                    async for msg in upstream:
                        if isinstance(msg, bytes):
                            await ws.send_bytes(msg)
                        else:
                            await ws.send_text(msg)
                except (WebSocketDisconnect, RuntimeError):
                    pass

            done, pending = await asyncio.wait(
                [asyncio.create_task(client_to_upstream()),
                 asyncio.create_task(upstream_to_client())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
    except Exception as e:
        logging.warning(f"Terminal WS proxy error: {e}")
    finally:
        try:
            await ws.close()
        except Exception:
            pass


_TERMINAL_BRIDGE_SCRIPT = (
    "<script>(function(){"
    "if(window.__mossTerminalBridge)return;window.__mossTerminalBridge=true;"
    "try{"
    "if(/[?&]embedded=1(?:&|$)/.test(window.location.search||'')){"
    "var st=document.createElement('style');"
    "st.textContent='.xterm>div[style*=\"xx-large\"]{display:none!important;}';"
    "(document.head||document.documentElement).appendChild(st);"
    "}"
    "}catch(e){}"
    "try{"
    "var _wrapAdd=function(orig){return function(type,listener,options){"
    "if(String(type||'').toLowerCase()==='beforeunload')return;"
    "return orig.call(this,type,listener,options);"
    "};};"
    "if(typeof EventTarget!=='undefined'&&EventTarget.prototype&&EventTarget.prototype.addEventListener){"
    "EventTarget.prototype.addEventListener=_wrapAdd(EventTarget.prototype.addEventListener);"
    "}"
    "if(typeof window.addEventListener==='function'&&"
    "(typeof EventTarget==='undefined'||window.addEventListener!==EventTarget.prototype.addEventListener)){"
    "window.addEventListener=_wrapAdd(window.addEventListener);"
    "}"
    "Object.defineProperty(window,'onbeforeunload',{"
    "configurable:true,get:function(){return null;},set:function(){}"
    "});"
    "}catch(e){}"
    "var _lastAct=0;function _pingAct(){"
    "var now=Date.now();if(now-_lastAct<3000)return;_lastAct=now;"
    "try{if(window.parent&&window.parent!==window){window.parent.postMessage({type:'moss:terminal-activity'},window.location.origin);}}catch(_){}"
    "}"
    "window.addEventListener('pointerdown',_pingAct,true);"
    "window.addEventListener('keydown',function(e){"
    "if(!e||e.isComposing)return;"
    "_pingAct();"
    "if(window.parent&&window.parent!==window){"
    "var k=e.key;"
    "if(k==='Escape'||k==='Enter'||(e.ctrlKey&&!e.metaKey&&!e.altKey&&(k==='c'||k==='C'))){"
    "try{window.parent.postMessage({type:'moss:panel-terminal-key',key:k,ctrlKey:!!e.ctrlKey},window.location.origin);}catch(_){}"
    "}"
    "}"
    "if(!e.ctrlKey||!e.shiftKey||e.metaKey||e.altKey||e.repeat)return;"
    "var payload=null;"
    "if(e.code==='BracketLeft'){payload={type:'moss:focus-composer',mode:'prev',from:'terminal',alreadyInComposer:false};}"
    "else if(e.code==='BracketRight'){payload={type:'moss:focus-composer',mode:'next',from:'terminal',alreadyInComposer:false};}"
    "if(!payload)return;"
    "e.preventDefault();e.stopPropagation();if(e.stopImmediatePropagation)e.stopImmediatePropagation();"
    "try{if(window.parent&&window.parent!==window){window.parent.postMessage(payload,window.location.origin);}}catch(_){}"
    "},true);"
    "})();</script>"
)


def _inject_terminal_bridge(html_bytes: bytes) -> bytes:
    """Inject leave-alert suppression and parent shortcut bridge into ttyd HTML."""
    if not html_bytes or b"__mossTerminalBridge" in html_bytes:
        return html_bytes
    snippet = _TERMINAL_BRIDGE_SCRIPT.encode("utf-8")
    lower = html_bytes.lower()
    head_idx = lower.find(b"<head")
    if head_idx != -1:
        gt_idx = lower.find(b">", head_idx)
        if gt_idx != -1:
            pos = gt_idx + 1
            return html_bytes[:pos] + snippet + html_bytes[pos:]
    script_idx = lower.find(b"<script")
    if script_idx != -1:
        return html_bytes[:script_idx] + snippet + html_bytes[script_idx:]
    return snippet + html_bytes


@router.get("/terminal/{path:path}")
async def proxy_ttyd_http(request: Request, path: str = ""):
    args = _terminal_target(request)
    if not args:
        return Response(content="Terminal access denied", status_code=403)
    # ttyd's browser client needs arg on the page/token requests. Rebuild the
    # query so an untrusted client cannot replace the already-authorized target.
    from urllib.parse import urlencode
    query = [(key, value) for key, value in request.query_params.multi_items()
             if key not in {"session", "arg", "window"}]
    query.extend(("arg", arg) for arg in args)
    url = f"{TTYD_HTTP}/{path}?{urlencode(query)}"
    async with httpx.AsyncClient() as client:
        resp = await client.request(
            method=request.method,
            url=url,
            headers={k: v for k, v in request.headers.items() if k.lower() not in ("host",)},
            content=await request.body(),
            follow_redirects=True,
            timeout=30,
        )
    excluded = {"content-encoding", "content-length", "transfer-encoding"}
    headers = {k: v for k, v in resp.headers.items() if k.lower() not in excluded}
    content = resp.content
    content_type = (resp.headers.get("content-type") or "").lower()
    if resp.status_code == 200 and "text/html" in content_type:
        content = _inject_terminal_bridge(content)
    return Response(content=content, status_code=resp.status_code, headers=headers)
