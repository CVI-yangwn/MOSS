"""Regression tests for:
1. Suppressing ttyd's beforeunload ("Leave site?" / "是否切换网页") prompt when switching chats.
2. Keyboard shortcuts (Ctrl+Shift+[ and Ctrl+Shift+]) to focus/switch chat composers across
   split terminals, side-by-side chat splits, and /multi multi-window mode.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from moss.api import terminal
from moss.auth import CurrentUser


REPO = Path(__file__).resolve().parents[1]
STATIC = REPO / "moss" / "static"


class _Params(dict):
    def multi_items(self):
        return list(self.items())


def test_inject_terminal_bridge_inserts_into_head_and_is_idempotent():
    raw = b'<!DOCTYPE html><html><head><title>ttyd</title></head><body><script>window.addEventListener("beforeunload",()=>{})</script></body></html>'
    injected = terminal._inject_terminal_bridge(raw)
    assert b"__mossTerminalBridge" in injected
    assert b"beforeunload" in injected
    assert b"moss:focus-composer" in injected
    # Must execute before ttyd's own script tag.
    assert injected.index(b"__mossTerminalBridge") < injected.index(b'window.addEventListener("beforeunload"')
    # Idempotent if run twice.
    assert terminal._inject_terminal_bridge(injected) == injected


def test_proxy_ttyd_http_injects_bridge_only_for_html(monkeypatch):
    monkeypatch.setattr(terminal, "_terminal_target", lambda req: ("--tmux", "demo"))

    class _FakeResp:
        def __init__(self, content: bytes, content_type: str, status_code: int = 200):
            self.content = content
            self.headers = {"content-type": content_type, "content-length": str(len(content))}
            self.status_code = status_code

    responses = {
        "html": _FakeResp(b"<!DOCTYPE html><html><head></head><body>ttyd</body></html>", "text/html; charset=utf-8"),
        "token": _FakeResp(b'{"token":""}', "application/json"),
    }

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, **kwargs):
            return responses["token"] if "/token" in url else responses["html"]

    monkeypatch.setattr(terminal.httpx, "AsyncClient", lambda: _FakeClient())

    async def _body():
        return b""

    html_req = SimpleNamespace(method="GET", query_params=_Params(session="s1"), headers={}, body=_body)
    token_req = SimpleNamespace(method="GET", query_params=_Params(session="s1"), headers={}, body=_body)

    html_resp = asyncio.run(terminal.proxy_ttyd_http(html_req, ""))
    token_resp = asyncio.run(terminal.proxy_ttyd_http(token_req, "token"))

    assert b"__mossTerminalBridge" in html_resp.body
    assert b"beforeunload" in html_resp.body
    assert token_resp.body == b'{"token":""}'


def test_ttyd_launch_scripts_disable_leave_alert():
    for rel in ("scripts/bootstrap.sh", "scripts/watchdog.sh"):
        text = (REPO / rel).read_text(encoding="utf-8")
        assert "-t disableLeaveAlert=true" in text, f"{rel} missing -t disableLeaveAlert=true"


def test_modified_frontend_scripts_pass_node_syntax_check():
    node = shutil.which("node")
    if not node:
        pytest.skip("node required for JS syntax check")

    def _check(label: str, code: str):
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=True) as f:
            f.write(code)
            f.flush()
            res = subprocess.run([node, "--check", f.name], capture_output=True, text=True)
            assert res.returncode == 0, f"{label} syntax error:\n{res.stderr}"

    for rel in ("moss/static/index.html", "moss/static/multi.html"):
        html = (REPO / rel).read_text(encoding="utf-8")
        scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)
        assert scripts
        for idx, code in enumerate(scripts):
            _check(f"{rel}#script{idx}", code)

    bridge = re.search(r"<script>(.*)</script>", terminal._TERMINAL_BRIDGE_SCRIPT, re.S)
    assert bridge is not None
    _check("_TERMINAL_BRIDGE_SCRIPT", bridge.group(1))


def test_terminal_bridge_runtime_blocks_beforeunload_and_posts_shortcuts_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node required for JS runtime test")
    bridge = re.search(r"<script>(.*)</script>", terminal._TERMINAL_BRIDGE_SCRIPT, re.S).group(1)
    harness = r"""
const vm = require('vm');
const assert = require('assert');
const code = process.env.BRIDGE_JS;

const listeners = new Map();
function EventTarget() {}
EventTarget.prototype.addEventListener = function(type, fn, opts) {
  if (!listeners.has(type)) listeners.set(type, []);
  listeners.get(type).push({ target: this, fn, opts });
};

const posted = [];
const sandbox = {
  EventTarget,
  location: { origin: 'http://moss.test' },
  parent: {
    postMessage(msg, origin) { posted.push({ msg, origin }); }
  },
};
sandbox.window = sandbox;
sandbox.document = Object.create(EventTarget.prototype);
Object.setPrototypeOf(sandbox, EventTarget.prototype);

vm.runInNewContext(code, sandbox);

// 1. Subsequent beforeunload registration & onbeforeunload assignment must be blocked.
sandbox.window.addEventListener('beforeunload', () => 'Leave?');
sandbox.document.addEventListener('beforeunload', () => 'Leave?');
sandbox.window.onbeforeunload = () => 'Leave?';
assert.strictEqual((listeners.get('beforeunload') || []).length, 0);
assert.strictEqual(sandbox.window.onbeforeunload, null);

// 2. Dispatch keydown events through captured listener.
const keyListeners = listeners.get('keydown') || [];
assert.strictEqual(keyListeners.length, 1);
assert.strictEqual(keyListeners[0].opts, true); // capture phase

function fire(ev) {
  let prevented = false, stopped = false, immediate = false;
  const e = {
    altKey: false, ctrlKey: false, metaKey: false, shiftKey: false,
    isComposing: false, repeat: false, code: '',
    preventDefault() { prevented = true; },
    stopPropagation() { stopped = true; },
    stopImmediatePropagation() { immediate = true; },
    ...ev,
  };
  keyListeners[0].fn(e);
  return { prevented, stopped, immediate };
}

// Ctrl+L (terminal clear), Alt+I (macOS Chrome reserved), and Cmd+Shift+[ (macOS Chrome tab switch) must NOT be intercepted.
for (const ignored of [
  { ctrlKey: true, code: 'KeyL' },
  { altKey: true, code: 'KeyI' },
  { metaKey: true, shiftKey: true, code: 'BracketLeft' },
  { ctrlKey: true, code: 'BracketLeft' },
]) {
  const res = fire(ignored);
  assert.strictEqual(res.prevented, false);
  assert.strictEqual(posted.filter((p) => p.msg && p.msg.type === 'moss:focus-composer').length, 0);
}

// Ctrl+Shift+[ and Ctrl+Shift+] MUST be intercepted and posted to same-origin parent.
for (const [ev, expected] of [
  [{ ctrlKey: true, shiftKey: true, code: 'BracketLeft' }, { type: 'moss:focus-composer', mode: 'prev', from: 'terminal', alreadyInComposer: false }],
  [{ ctrlKey: true, shiftKey: true, code: 'BracketRight' }, { type: 'moss:focus-composer', mode: 'next', from: 'terminal', alreadyInComposer: false }],
]) {
  posted.length = 0;
  const r = fire(ev);
  assert.strictEqual(r.prevented, true);
  assert.strictEqual(r.stopped, true);
  assert.strictEqual(r.immediate, true);
  const focusMsgs = posted.filter((p) => p.msg && p.msg.type === 'moss:focus-composer');
  assert.strictEqual(focusMsgs.length, 1);
  assert.strictEqual(focusMsgs[0].origin, 'http://moss.test');
  assert.deepStrictEqual(JSON.parse(JSON.stringify(focusMsgs[0].msg)), expected);
}
console.log('BRIDGE_RUNTIME_OK');
"""
    res = subprocess.run(
        [node, "-e", harness],
        env={**os.environ, "BRIDGE_JS": bridge},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "BRIDGE_RUNTIME_OK" in res.stdout


def test_multi_html_runtime_shortcuts_and_origin_guard_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node required for JS runtime test")
    html = (STATIC / "multi.html").read_text(encoding="utf-8")
    script = re.search(r"<script>(.*)</script>", html, re.S).group(1)
    harness = r"""
const vm = require('vm');
const assert = require('assert');
const code = process.env.MULTI_JS;

function makeEl(tag, id) {
  const listeners = {};
  const classes = new Set();
  const children = [];
  const el = {
    tagName: tag.toUpperCase(),
    id: id || '',
    style: {},
    dataset: {},
    textContent: '',
    value: '',
    clientWidth: 1400,
    clientHeight: 800,
    focused: false,
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      toggle(c, on) { if (on === undefined) { if (classes.has(c)) classes.delete(c); else classes.add(c); } else if (on) classes.add(c); else classes.delete(c); },
      contains(c) { return classes.has(c); },
    },
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    removeEventListener() {},
    appendChild(c) { children.push(c); return c; },
    remove() {},
    contains() { return false; },
    closest() { return null; },
    focus() { this.focused = true; },
    _children: children,
    _idxEl: null,
    _frameEl: null,
    _headEl: null,
    set innerHTML(v) {
      this._html = v;
      if (v.includes('win-idx')) {
        this._idxEl = makeEl('span');
        this._headEl = makeEl('div');
        this._headEl.querySelectorAll = () => [];
        this._frameEl = makeEl('iframe');
        this._frameEl.posted = [];
        this._frameEl.contentWindow = {
          focused: false,
          focus() { this.focused = true; },
          postMessage(msg, origin) { el._frameEl.posted.push({ msg, origin }); },
        };
      }
    },
    querySelector(sel) {
      if (sel === 'iframe') return this._frameEl;
      if (sel === '.win-head') return this._headEl;
      if (sel === '.win-idx') return this._idxEl;
      if (sel.startsWith('.rz')) return makeEl('div');
      return makeEl('div');
    },
    querySelectorAll() { return []; },
  };
  return el;
}

const byId = {
  ws: makeEl('div', 'ws'),
  shield: makeEl('div', 'shield'),
  picker: makeEl('div', 'picker'),
  pq: makeEl('input', 'pq'),
  plist: makeEl('div', 'plist'),
  empty: makeEl('div', 'empty'),
  toast: makeEl('div', 'toast'),
  addBtn: makeEl('button', 'addBtn'),
  emptyAdd: makeEl('button', 'emptyAdd'),
  tileBtn: makeEl('button', 'tileBtn'),
  cascadeBtn: makeEl('button', 'cascadeBtn'),
};

const winListeners = {};
const storage = {
  moss_multi_layout: JSON.stringify([
    { id: 'w1', sid: 's1', harness: 'claude', title: 'W1', sub: '', mode: 'chat', x: 0, y: 0, w: 400, h: 300, z: 1, max: false },
    { id: 'w2', sid: 's2', harness: 'claude', title: 'W2', sub: '', mode: 'chat', x: 420, y: 0, w: 400, h: 300, z: 2, max: false },
    { id: 'w3', sid: 's1', harness: 'claude', title: 'W3', sub: '', mode: 'term', x: 840, y: 0, w: 400, h: 300, z: 3, max: false },
  ]),
};

const sandbox = {
  document: {
    visibilityState: 'visible',
    activeElement: null,
    getElementById: (id) => byId[id] || makeEl('div', id),
    createElement: (tag) => makeEl(tag),
    addEventListener() {},
  },
  location: { origin: 'http://moss.test' },
  localStorage: {
    getItem: (k) => (k in storage ? storage[k] : null),
    setItem: (k, v) => { storage[k] = String(v); },
  },
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve([]) }),
  addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
  removeEventListener() {},
  setInterval: () => 1,
  setTimeout: (fn) => 1,
  clearTimeout() {},
  URLSearchParams,
  Date, Math, Array, Set, Number, String, JSON, Promise, Object,
  encodeURIComponent,
};
sandbox.window = sandbox;

vm.runInNewContext(code, sandbox);

const wins = byId.ws._children;
assert.strictEqual(wins.length, 3);
assert.deepStrictEqual(wins.map(w => w._idxEl.textContent), ['1', '2', '3']);

const onMsg = (ev) => (winListeners.message || []).forEach(fn => fn(ev));
const onKey = (ev) => (winListeners.keydown || []).forEach(fn => fn({
  altKey: false, ctrlKey: false, metaKey: false, shiftKey: false,
  isComposing: false, repeat: false, code: '',
  preventDefault() {}, stopPropagation() {},
  ...ev,
}));

// Cross-origin message must be ignored.
onMsg({ origin: 'http://evil.test', source: wins[2]._frameEl.contentWindow, data: { type: 'moss:focus-composer', mode: 'next', alreadyInComposer: false } });
assert.strictEqual(wins[0]._frameEl.posted.length, 0);

// Ctrl+Shift+] from Remote terminal window (#3) jumps to Chat window #1 composer.
onMsg({ origin: 'http://moss.test', source: wins[2]._frameEl.contentWindow, data: { type: 'moss:focus-composer', mode: 'next', from: 'terminal', alreadyInComposer: false } });
assert.strictEqual(wins[0].classList.contains('active'), true);
assert.strictEqual(wins[0]._frameEl.posted.length, 1);
assert.deepStrictEqual(JSON.parse(JSON.stringify(wins[0]._frameEl.posted[0].msg)), { type: 'moss:focus-composer-now' });

// Ctrl+Shift+] from Chat window #1 (already in composer) cycles to Chat window #2 composer.
onMsg({ origin: 'http://moss.test', source: wins[0]._frameEl.contentWindow, data: { type: 'moss:focus-composer', mode: 'next', alreadyInComposer: true } });
assert.strictEqual(wins[1].classList.contains('active'), true);
assert.strictEqual(wins[1]._frameEl.posted.length, 1);
assert.deepStrictEqual(JSON.parse(JSON.stringify(wins[1]._frameEl.posted[0].msg)), { type: 'moss:focus-composer-now' });

// Ctrl+Shift+[ from Chat window #2 (already in composer) switches back to Chat window #1 composer.
onMsg({ origin: 'http://moss.test', source: wins[1]._frameEl.contentWindow, data: { type: 'moss:focus-composer', mode: 'prev', alreadyInComposer: true } });
assert.strictEqual(wins[0].classList.contains('active'), true);
assert.strictEqual(wins[0]._frameEl.posted.length, 2);

// Top-level Ctrl+Shift+] focuses the active Chat window (#1) composer, while Alt+I is ignored.
onKey({ altKey: true, code: 'KeyI' });
assert.strictEqual(wins[0]._frameEl.posted.length, 2);
onKey({ ctrlKey: true, shiftKey: true, code: 'BracketRight' });
assert.strictEqual(wins[0].classList.contains('active'), true);
assert.strictEqual(wins[0]._frameEl.posted.length, 3);

console.log('MULTI_RUNTIME_OK');
"""
    res = subprocess.run(
        [node, "-e", harness],
        env={**os.environ, "MULTI_JS": script},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "MULTI_RUNTIME_OK" in res.stdout


def test_index_html_declares_split_and_multi_shortcuts_and_refs():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'ref="chatSplitFrame"' in html
    assert 'ref="tmuxInputRef"' in html
    assert "function parseComposerShortcut(e)" in html
    assert "function handleComposerShortcut(" in html
    assert "function handleWindowShortcutMessage(" in html
    assert "moss:focus-composer-now" in html
    assert "<kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>[</kbd> / <kbd>]</kbd>" in html


def _playwright_browser():
    playwright = pytest.importorskip("playwright.sync_api")
    engine = playwright.sync_playwright().start()
    executable = os.getenv("MOSS_TEST_CHROMIUM") or shutil.which("google-chrome") or engine.chromium.executable_path
    if not executable or not Path(executable).is_file() or not hasattr(playwright.Page, "route_web_socket"):
        engine.stop()
        pytest.skip("Chromium and Playwright 1.48+ required for browser tests")
    browser = engine.chromium.launch(executable_path=executable)
    return engine, browser


def _fake_ttyd_html() -> bytes:
    raw = b"""<!DOCTYPE html><html><head><title>ttyd</title></head><body>
    <textarea id="xterm-input" class="xterm-helper-textarea"></textarea>
    <script>
      window.addEventListener('beforeunload', function(e) {
        e.preventDefault();
        e.returnValue = 'Leave site?';
        return 'Leave site?';
      });
      window.onbeforeunload = function() { return 'Leave site?'; };
      window.__beforeunloadDispatchedDefaultPrevented = false;
      window.__termKeys = [];
      document.getElementById('xterm-input').addEventListener('keydown', function(e) {
        window.__termKeys.push(e.code);
      });
    </script>
    </body></html>"""
    return terminal._inject_terminal_bridge(raw)


def _route_moss_fixture(route):
    url = route.request.url
    path = urlsplit(url).path
    s1 = {
        "sessionId": "sess-1", "localSessionId": "sess-1", "harness": "claude", "kind": "claude",
        "alive": True, "accessLevel": "write", "inTmux": "demo-1", "tmuxSession": "demo-1",
        "cwd": "/demo-1", "cwdShort": "demo-1", "title": "Session One",
        "ownerUserId": "user:demo", "messageCount": 4,
    }
    s2 = {
        "sessionId": "sess-2", "localSessionId": "sess-2", "harness": "claude", "kind": "claude",
        "alive": True, "accessLevel": "write", "inTmux": "demo-2", "tmuxSession": "demo-2",
        "cwd": "/demo-2", "cwdShort": "demo-2", "title": "Session Two",
        "ownerUserId": "user:demo", "messageCount": 4,
    }
    if path == "/":
        return route.fulfill(path=STATIC / "index.html")
    if path == "/multi":
        return route.fulfill(path=STATIC / "multi.html")
    if path.startswith("/terminal"):
        return route.fulfill(body=_fake_ttyd_html(), content_type="text/html; charset=utf-8")
    if path.startswith("/static/"):
        asset = (STATIC / path.removeprefix("/static/")).resolve()
        if asset.is_relative_to(STATIC.resolve()) and asset.is_file():
            return route.fulfill(path=asset)
        return route.fulfill(status=404)
    responses = {
        "/api/auth/me": {"username": "demo", "user_id": "user:demo", "authenticated": True, "config_mode_chosen": True},
        "/api/auth/session-groups": {"ok": True, "groups": []},
        "/api/agent/sessions": [s1, s2],
        "/api/agent/sessions/sess-1": s1,
        "/api/agent/sessions/sess-2": s2,
        "/api/tmux/sessions": [
            {"name": "demo-1", "agentType": "claude", "hasAgent": True, "agentSession": s1},
            {"name": "demo-2", "agentType": "claude", "hasAgent": True, "agentSession": s2},
        ],
        "/api/tmux/tree": [
            {"name": "demo-1", "windows": [{"index": 0, "name": "main", "agent": s1}]},
            {"name": "demo-2", "windows": [{"index": 0, "name": "main", "agent": s2}]},
        ],
        "/api/agent/sessions/sess-1/history": {
            "success": True,
            "messages": [{"role": "user", "uuid": "u1", "content": "hi 1"}, {"role": "assistant", "uuid": "a1", "content": "hello 1"}],
        },
        "/api/agent/sessions/sess-2/history": {
            "success": True,
            "messages": [{"role": "user", "uuid": "u2", "content": "hi 2"}, {"role": "assistant", "uuid": "a2", "content": "hello 2"}],
        },
    }
    route.fulfill(json=responses.get(path, {}))


def test_browser_terminal_no_leave_alert_and_split_shortcuts():
    engine, browser = _playwright_browser()
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 800})
        page.set_default_timeout(6000)
        page.route("**/*", _route_moss_fixture)
        page.route_web_socket("**/*", lambda ws: None)

        dialogs = []
        page.on("dialog", lambda d: (dialogs.append(d.message), d.dismiss()))

        page.goto("http://moss.test/?session=sess-1&harness=claude")
        page.locator("#app:not([inert])").wait_for()
        page.locator('textarea[aria-label="Message to agent"]').wait_for()

        # 1. Open Remote split terminal iframe and verify beforeunload is blocked + Alt+I focuses composer.
        page.locator("#session-tab-terminal").click()
        term_frame = page.frame_locator("#session-panel-terminal")
        term_input = term_frame.locator("#xterm-input")
        term_input.wait_for()
        term_input.click()

        # Verify beforeunload event inside ttyd iframe is NOT canceled (would trigger browser prompt).
        real_frame = page.frame(url=re.compile(r"/terminal"))
        assert real_frame is not None
        canceled = real_frame.evaluate(
            "(() => { const ev = new Event('beforeunload', { cancelable: true }); window.dispatchEvent(ev); return ev.defaultPrevented || window.onbeforeunload !== null; })()"
        )
        assert canceled is False

        # Press Ctrl+Shift+[ while focus is inside the terminal iframe -> focus returns to chat composer,
        # and xterm does not receive the keydown.
        page.keyboard.press("Control+Shift+BracketLeft")
        page.wait_for_function("document.activeElement && document.activeElement.getAttribute('aria-label') === 'Message to agent'")
        assert real_frame.evaluate("window.__termKeys") == []

        # Switch to sess-2 via sidebar while split terminal is open -> zero browser leave dialogs.
        page.locator(".sidebar .session-item", has_text="Session Two").first.click()
        page.wait_for_function("document.body.innerText.includes('hello 2')")
        assert dialogs == []

        # Close split terminal and open side-by-side chatSplit via localStorage + reload.
        page.evaluate(
            """() => {
                localStorage.setItem('moss_chat_split', JSON.stringify({ sid: 'sess-1', harness: 'claude', title: 'Session One', width: 480 }));
            }"""
        )
        page.goto("http://moss.test/?session=sess-2&harness=claude")
        page.locator("#app:not([inert])").wait_for()
        page.locator('textarea[aria-label="Message to agent"]').wait_for()
        split_iframe = page.locator(".chat-split iframe")
        split_iframe.wait_for()
        split_frame = page.frame_locator(".chat-split iframe")
        split_composer = split_frame.locator('textarea[aria-label="Message to agent"]')
        split_composer.wait_for()

        # Click outside composer, press Ctrl+Shift+[ -> focuses left main composer.
        page.locator(".main-header").click()
        page.keyboard.press("Control+Shift+BracketLeft")
        page.wait_for_function("document.activeElement && document.activeElement.getAttribute('aria-label') === 'Message to agent'")

        # Press Ctrl+Shift+] -> switches to right split composer.
        page.keyboard.press("Control+Shift+BracketRight")
        page.wait_for_function("document.activeElement && document.activeElement.tagName === 'IFRAME'")
        split_real_frame = page.frame(url=re.compile(r"embed=1"))
        assert split_real_frame is not None
        split_real_frame.wait_for_function(
            "document.activeElement && document.activeElement.getAttribute('aria-label') === 'Message to agent'"
        )

        # Press Ctrl+Shift+[ from inside right split composer -> switches back to left main composer.
        page.keyboard.press("Control+Shift+BracketLeft")
        page.wait_for_function("document.activeElement && document.activeElement.getAttribute('aria-label') === 'Message to agent'")

        page.close()
    finally:
        browser.close()
        engine.stop()


def test_browser_multi_window_shortcuts_cycle_and_direct_jump():
    engine, browser = _playwright_browser()
    try:
        page = browser.new_page(viewport={"width": 1440, "height": 800})
        page.set_default_timeout(6000)
        page.route("**/*", _route_moss_fixture)
        page.route_web_socket("**/*", lambda ws: None)

        page.add_init_script(
            """localStorage.setItem('moss_multi_layout', JSON.stringify([
                { id: 'w1', sid: 'sess-1', harness: 'claude', title: 'Win 1', sub: 'demo-1', mode: 'chat', x: 10, y: 10, w: 450, h: 420, z: 1, max: false },
                { id: 'w2', sid: 'sess-2', harness: 'claude', title: 'Win 2', sub: 'demo-2', mode: 'chat', x: 470, y: 10, w: 450, h: 420, z: 2, max: false },
                { id: 'w3', sid: 'sess-1', harness: 'claude', title: 'Win 3 Term', sub: 'demo-1', mode: 'term', x: 930, y: 10, w: 450, h: 420, z: 3, max: false }
            ]));"""
        )
        page.goto("http://moss.test/multi")
        page.locator(".win").nth(2).wait_for()
        assert page.locator(".win .win-idx").all_inner_texts() == ["1", "2", "3"]

        # Wait for both chat iframes and the terminal iframe to load.
        f1 = page.frame(url=re.compile(r"session=sess-1.*embed=1"))
        f2 = page.frame(url=re.compile(r"session=sess-2.*embed=1"))
        f3 = page.frame(url=re.compile(r"/terminal/\?mode=remote"))
        assert f1 and f2 and f3
        f1.locator('textarea[aria-label="Message to agent"]').wait_for()
        f2.locator('textarea[aria-label="Message to agent"]').wait_for()
        f3.locator("#xterm-input").wait_for()

        # Focus inside Remote terminal window (#3), press Ctrl+Shift+] -> jumps to next Chat window (#1) composer.
        f3.locator("#xterm-input").click()
        page.keyboard.press("Control+Shift+BracketRight")
        f1.wait_for_function("document.activeElement && document.activeElement.getAttribute('aria-label') === 'Message to agent'")
        assert page.locator(".win").nth(0).evaluate("el => el.classList.contains('active')")

        # Press Ctrl+Shift+] again -> cycles to Chat window #2 composer.
        page.keyboard.press("Control+Shift+BracketRight")
        f2.wait_for_function("document.activeElement && document.activeElement.getAttribute('aria-label') === 'Message to agent'")
        assert page.locator(".win").nth(1).evaluate("el => el.classList.contains('active')")

        # Press Ctrl+Shift+[ -> switches back to window #1 composer.
        page.keyboard.press("Control+Shift+BracketLeft")
        f1.wait_for_function("document.activeElement && document.activeElement.getAttribute('aria-label') === 'Message to agent'")

        page.close()
    finally:
        browser.close()
        engine.stop()
