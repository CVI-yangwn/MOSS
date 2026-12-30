"""Regression tests for:
1. Pending agy sessions (`tmux:agy:%<paneId>`) connecting to Remote terminal without
   double-unquote corruption of `%<digits>` in query params or Referer headers.
2. Preventing shell-launched Codex/Claude windows from prematurely auto-switching to
   Chat while a blocking startup prompt (update available, workspace trust, model
   upgrade, theme/login, or booting screen) is active in the terminal.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from moss.agent_bridge.agy import AgyHarness
from moss.agent_bridge.base import AgentSession
from moss.api import sessions as sessions_api
from moss.api import terminal
from moss.auth import CurrentUser
from moss.session_manager import _detect_tmux_waiting, inspect_auto_chat_readiness


REPO = Path(__file__).resolve().parents[1]
STATIC = REPO / "moss" / "static"


class _Params(dict):
    def multi_items(self):
        return list(self.items())


def _req(params: dict, headers: dict | None = None):
    return SimpleNamespace(query_params=_Params(params), headers=headers or {}, cookies={})


@pytest.mark.parametrize("pane_id", ["%52", "%101", "%20", "%42"])
def test_agy_pending_remote_preserves_percent_pane_id_without_double_unquote(monkeypatch, pane_id):
    expected_sid = f"tmux:agy:{pane_id}"
    live = AgentSession(
        "agy", expected_sid, "/workspace",
        alive=True, tmux_session="work:0", raw={"tmuxPaneId": pane_id},
    )
    seen = []

    def strict_live(self, sid: str):
        seen.append(sid)
        return live if sid == expected_sid else None

    monkeypatch.setattr(AgyHarness, "_live_session", strict_live)
    monkeypatch.setattr(terminal, "current_user", lambda r: CurrentUser("user:alice", "alice", True))
    monkeypatch.setattr(terminal, "can_read_session", lambda meta, user: True)

    # 1. Direct /terminal/ or /terminal/ws request: Starlette already decoded %25 -> %.
    req_direct = _req({"mode": "remote", "session": expected_sid, "harness": "agy"})
    assert terminal._terminal_target(req_direct) == ("--tmux-pane", pane_id)

    # 2. ttyd /terminal/token request: carries session only in Referer query string.
    from urllib.parse import quote
    encoded_sid = quote(expected_sid, safe="")
    req_referer = _req(
        {},
        headers={
            "host": "moss.example:8866",
            "referer": f"http://moss.example:8866/terminal/?mode=remote&session={encoded_sid}&harness=agy",
        },
    )
    assert terminal._terminal_target(req_referer) == ("--tmux-pane", pane_id)

    # 3. Missing harness query param still resolves tmux:agy:%paneId cleanly.
    req_no_harness = _req({"mode": "remote", "session": expected_sid})
    assert terminal._terminal_target(req_no_harness) == ("--tmux-pane", pane_id)

    assert seen == [expected_sid, expected_sid, expected_sid]


def test_codex_update_prompt_blocks_auto_chat_until_dismissed():
    update_screen = """
✨ Update available! 0.140.0 -> 0.141.0
Release notes: https://github.com/openai/codex/releases

  › 1. Update now (runs `npm install -g @openai/codex`)
    2. Skip
    3. Skip until next version

  Press enter to continue
"""
    res = inspect_auto_chat_readiness(update_screen, "codex")
    assert res["blocked"] is True
    assert res["ready"] is False
    assert "更新" in res["reason"]

    # After user picks "2. Skip", Codex renders its main composer below the scrollback.
    after_skip = update_screen + """
╭──────────────────────────────────────────╮
│ >_ OpenAI Codex (v0.140.0)               │
╰──────────────────────────────────────────╯

› Ask Codex anything...
  ? for shortcuts · 100% context left
"""
    res2 = inspect_auto_chat_readiness(after_skip, "codex")
    assert res2["blocked"] is False
    assert res2["ready"] is True


@pytest.mark.parametrize(
    ("harness", "screen", "expect_blocked"),
    [
        (
            "codex",
            "Do you trust the contents of this directory?\n\n› 1. Yes, continue\n  2. No, quit\nPress enter to confirm",
            True,
        ),
        (
            "codex",
            "A newer model is available\n› 1. Try new model\n  2. Use existing model",
            True,
        ),
        (
            "codex",
            "OpenAI Codex v0.140.0\nInitializing...",
            True,
        ),
        (
            "codex",
            "╭───────────────╮\n│ OpenAI Codex  │\n╰───────────────╯\n› Implement a feature\n? for shortcuts",
            False,
        ),
        (
            "claude",
            "Do you trust the files in this folder?\n\n❯ 1. Yes, I trust this folder\n  2. No, exit",
            True,
        ),
        (
            "claude",
            "Choose the text style that looks best with your terminal:\n❯ 1. Dark mode\n  2. Light mode",
            True,
        ),
        (
            "claude",
            "WARNING: Claude Code running in Bypass Permissions mode\n❯ 1. No, exit\n  2. Yes, I accept",
            True,
        ),
        (
            "claude",
            "Loading Claude Code...",
            True,
        ),
        (
            "claude",
            "╭─── Claude Code ───╮\n│ Welcome back!     │\n╰───────────────────╯\n❯ \n? for shortcuts",
            False,
        ),
        (
            "claude",
            "✻ Thinking… (esc to interrupt)",
            False,
        ),
    ],
)
def test_codex_and_claude_auto_chat_readiness_cases(harness, screen, expect_blocked):
    res = inspect_auto_chat_readiness(screen, harness)
    assert res["blocked"] is expect_blocked
    assert res["ready"] is (not expect_blocked)


def test_tmux_tree_endpoint_checks_startup_readiness_for_check_window(monkeypatch):
    monkeypatch.setattr(sessions_api, "current_user", lambda r: CurrentUser("user:alice", "alice", True))
    monkeypatch.setattr(sessions_api, "list_tmux_sessions", lambda force=False: [{"name": "work", "cwd": "/repo"}])
    monkeypatch.setattr(
        sessions_api,
        "_tmux_windows_by_session",
        lambda: {"work": [{"index": 1, "name": "codex", "windowId": "@1", "paneId": "%42", "cwd": "/repo", "panes": 1}]},
    )
    monkeypatch.setattr(
        sessions_api,
        "list_tmux_agent_sessions",
        lambda user: [{
            "sessionId": "codex-sid-1",
            "harness": "codex",
            "title": "codex",
            "tmuxSession": "work:1",
            "tmuxWindowId": "@1",
            "tmuxPaneId": "%42",
        }],
    )
    monkeypatch.setattr(sessions_api, "_pane_claude_sessions", lambda: {})

    calls = []
    state = {"blocked": True, "reason": "终端正在询问是否更新"}

    def fake_check(pane_target: str, harness: str):
        calls.append((pane_target, harness))
        return {"ready": not state["blocked"], "blocked": state["blocked"], "reason": state["reason"] if state["blocked"] else ""}

    monkeypatch.setattr(sessions_api, "check_tmux_pane_auto_chat_ready", fake_check)

    req = SimpleNamespace(query_params=_Params({}), headers={}, cookies={})

    # Without check_window: does not run capture-pane.
    resp_unchecked = asyncio.run(sessions_api.tmux_tree(req, force_refresh=False, check_window=None))
    data_unchecked = json.loads(resp_unchecked.body)
    assert calls == []
    assert "autoChatBlocked" not in data_unchecked[0]["windows"][0]["agent"]

    # With check_window while blocked: marks autoChatBlocked=True.
    resp_blocked = asyncio.run(sessions_api.tmux_tree(req, force_refresh=False, check_window="work:1"))
    data_blocked = json.loads(resp_blocked.body)
    assert calls == [("%42", "codex")]
    agent_blocked = data_blocked[0]["windows"][0]["agent"]
    assert agent_blocked["autoChatBlocked"] is True
    assert "更新" in agent_blocked["autoChatBlockReason"]

    # Once user dismisses prompt and agent becomes ready: autoChatBlocked clears.
    state["blocked"] = False
    resp_ready = asyncio.run(sessions_api.tmux_tree(req, force_refresh=False, check_window="work:1"))
    data_ready = json.loads(resp_ready.body)
    agent_ready = data_ready[0]["windows"][0]["agent"]
    assert not agent_ready.get("autoChatBlocked")


def test_frontend_syntax_and_auto_chat_guard_and_multi_harness_param():
    node = shutil.which("node")
    for rel in ("index.html", "multi.html"):
        html = (STATIC / rel).read_text(encoding="utf-8")
        if node:
            for idx, code in enumerate(re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)):
                with tempfile.NamedTemporaryFile("w", suffix=".js", delete=True) as f:
                    f.write(code)
                    f.flush()
                    r = subprocess.run([node, "--check", f.name], capture_output=True, text=True)
                    assert r.returncode == 0, f"{rel}#script{idx}: {r.stderr}"
    index_html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "check_window" in index_html
    assert "autoChatBlocked" in index_html
    assert "autoChatBlockReason" in index_html
    multi_html = (STATIC / "multi.html").read_text(encoding="utf-8")
    assert "/terminal/?mode=remote&session=${sid}&harness=" in multi_html


def test_detect_tmux_waiting_ignores_prose_above_agy_or_codex_composer():
    # Exact reproduction of prose mentioning Update available! + numbered bullets above AGY composer.
    agy_prose_screen = """
2. 修复 Bug 1：shell 启动 agy 未发消息时点击 Remote 连不上
3. 修复 Bug 2：shell 启动 codex / claude 时终端还在弹更新/确认提示却直接跳
  • 识别 Update available! 同时排除 Codex › 1. Update now 这类菜单光标行，避免误判就绪。
  • 本轮两个 Bug 修复尚未 commit，你试用确认没问题后再一起提交。
────────────────────────────────────────────────────────────
> 就你现在这个窗口中，在agents显示“等你回答”，实际没有，这是怎么回事
──────────────────────────────────────────────────────────────────────────────────
>
──────────────────────────────────────────────────────────────────────────────────
esc to cancel                                  accept-edits · Gemini 4 Neon · high
"""
    assert _detect_tmux_waiting(agy_prose_screen) is None

    # Real Codex update menu with no main composer below must still be detected as waiting.
    real_codex_update = """
✨ Update available! 0.140.0 -> 0.141.0
  › 1. Update now
    2. Skip
  Press enter to continue
"""
    waiting = _detect_tmux_waiting(real_codex_update)
    assert waiting is not None and waiting["waiting"] is True
    assert [c["num"] for c in waiting.get("choices", [])] == ["1", "2"]

    # Once Codex returns to its main composer below the scrollback, no longer waiting.
    codex_after_skip = real_codex_update + "\n› Ask Codex anything...\n? for shortcuts\n"
    assert _detect_tmux_waiting(codex_after_skip) is None


def test_notification_jump_pin_to_bottom_survives_cached_scroll_race_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node required for JS runtime test")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    # Verify wiring across jump/select/loadHistory/explicit jump-up sites.
    assert "function pinToBottom(force = true)" in html
    assert "pinToBottom(true);" in html
    assert "nextTick(() => pinToBottom(true));" in html
    assert "@wheel.passive=\"onChatWheel\"" in html
    assert "@load.capture=\"onChatMediaLoad\"" in html

    # Extract the real scroll-pin implementation block from index.html and run it in Node.
    m = re.search(
        r"(    let _scrollPinSeq = 0;[\s\S]+?    function unfreeze\(\) \{[\s\S]+?    \})",
        html,
    )
    assert m is not None, "Could not locate scroll-pin block in index.html"
    snippet = m.group(1)

    harness = r"""
const vm = require('vm');
const assert = require('assert');
const code = process.env.SCROLL_JS;

const timers = [];
const rafs = [];
let now = 1000;
const frozen = { value: true };
const orchOpen = { value: false };
const el = { scrollTop: 200, scrollHeight: 15000, clientHeight: 800 };
const messagesContainer = { value: el };

const sandbox = {
  frozen,
  orchOpen,
  chatSplitResizing: { value: false },
  messagesContainer,
  Date: { now: () => now },
  nextTick: (fn) => fn(),
  requestAnimationFrame: (fn) => { rafs.push(fn); return rafs.length; },
  setTimeout: (fn, ms) => { const entry = { fn, at: now + ms, cleared: false }; timers.push(entry); return entry; },
  clearTimeout: (entry) => { if (entry) entry.cleared = true; },
  updateActivePrompt: () => {},
  jumpToPrompt: () => {},
  promptOutlineOpen: { value: false },
  activePromptKey: { value: '' },
  promptOutline: { value: [] },
  promptOutlineEl: { value: null },
  chatMessages: { value: [] },
  isNarrowScreen: { value: false },
  chatColPx: { value: 768 },
  chatColDragging: { value: false },
  computed: (fn) => ({ value: fn() }),
  ref: (v) => ({ value: v }),
  watch: () => {},
  _lsGet: () => null,
  _lsSet: () => {},
  window: { matchMedia: () => ({ matches: false, addEventListener() {} }) },
  document: { addEventListener() {}, removeEventListener() {}, body: { style: {} } },
  cancelAnimationFrame: () => {},
  cleanPreview: (s) => s,
};

vm.runInNewContext(code, sandbox);

// 1. User clicks notification jump -> pinToBottom(true) unfreezes and pins scrollTop.
sandbox.pinToBottom(true);
assert.strictEqual(frozen.value, false);
assert.strictEqual(el.scrollTop, 15000);

// 2. Simulate cached history / layout shift where browser fires onChatScroll while scrollTop lags behind new scrollHeight.
el.scrollHeight = 22000;
el.scrollTop = 1200;
sandbox.onChatScroll();
// Passive scroll during pin window MUST NOT re-freeze the chat!
assert.strictEqual(frozen.value, false);

// 3. Flush rAF + scheduled settle ticks -> scrollTop reaches latest bottom (22000).
while (rafs.length) rafs.shift()();
assert.strictEqual(el.scrollTop, 22000);

// 4. Image load expands height further -> onChatMediaLoad keeps chat at bottom.
el.scrollHeight = 24000;
sandbox.onChatMediaLoad();
assert.strictEqual(el.scrollTop, 24000);

// 5. User intentionally scrolls up with mouse wheel -> pin is cancelled and onChatScroll freezes.
sandbox.onChatWheel({ deltaY: -120 });
el.scrollTop = 4000;
sandbox.onChatScroll();
assert.strictEqual(frozen.value, true);

// 6. Later settle timers from earlier pin must NOT yank user back to bottom.
now += 1000;
for (const t of timers) { if (!t.cleared) t.fn(); }
assert.strictEqual(el.scrollTop, 4000);
console.log('SCROLL_PIN_OK');
"""
    res = subprocess.run(
        [node, "-e", harness],
        env={**os.environ, "SCROLL_JS": snippet},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "SCROLL_PIN_OK" in res.stdout


def test_agy_file_uri_and_hash_line_links_resolve_cleanly_backend_and_frontend(tmp_path):
    from moss.api import files as files_api

    sample_py = tmp_path / "demo_file.py"
    sample_py.write_text("print('ok')\n", encoding="utf-8")
    sample_png = tmp_path / "shot.png"
    sample_png.write_bytes(b"\x89PNG\r\n\x1a\n")

    # 1. Backend /share normalizes file:// URIs and #L line fragments & preserves image MIME on raw=1.
    assert files_api._strip_file_line_suffix(f"file://{sample_py}#L10-L25") == str(sample_py)
    assert files_api._strip_file_line_suffix(f"file://localhost{sample_py}#L5") == str(sample_py)
    assert files_api._strip_file_line_suffix(f"{sample_py}:12:4") == str(sample_py)

    resp_py = asyncio.run(files_api.share_file(path=f"file://{sample_py}#L1-L1", raw="1"))
    assert resp_py.status_code == 200

    resp_png = asyncio.run(files_api.share_file(path=f"file://{sample_png}", raw="1"))
    assert resp_png.status_code == 200
    assert (resp_png.media_type or "").startswith("image/")

    # 2. Frontend normalizeLocalFileHref / splitFileReference / localImageShareUrl in Node.
    node = shutil.which("node")
    if not node:
        pytest.skip("node required for JS runtime test")
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    m = re.search(
        r"(    function normalizeLocalFileHref\(value\) \{[\s\S]+?)\n\s*function renderLocalFileLinks\(",
        html,
    )
    assert m is not None, "Could not locate file link helpers in index.html"
    fn_code = m.group(1)
    harness = r"""
const vm = require('vm');
const assert = require('assert');
const sandbox = {
  _localImageExtRe: /\.(png|jpe?g|gif|webp|bmp|svg)$/i,
  encodeURIComponent,
  decodeURI,
};
vm.runInNewContext(process.env.FILE_JS, sandbox);

const ref1 = sandbox.splitFileReference('file:///ssd3/repo/app.py#L10-L25');
assert.strictEqual(ref1.path, '/ssd3/repo/app.py');
assert.strictEqual(ref1.line, 10);

const ref2 = sandbox.splitFileReference('file://localhost/home/u/my%20doc.md#L3');
assert.strictEqual(ref2.path, '/home/u/my doc.md');
assert.strictEqual(ref2.line, 3);

const ref3 = sandbox.splitFileReference('/ssd3/repo/app.py:42:7');
assert.strictEqual(ref3.path, '/ssd3/repo/app.py');
assert.strictEqual(ref3.line, 42);
assert.strictEqual(ref3.column, 7);

assert.strictEqual(
  sandbox.localImageShareUrl('file:///ssd3/repo/shot.png'),
  '/share?path=' + encodeURIComponent('/ssd3/repo/shot.png')
);
console.log('FILE_URI_OK');
"""
    res = subprocess.run(
        [node, "-e", harness],
        env={**os.environ, "FILE_JS": fn_code},
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    assert "FILE_URI_OK" in res.stdout
