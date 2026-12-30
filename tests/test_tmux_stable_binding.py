"""A Chat follows its tmux window, never a reused window index or cwd."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from moss import session_manager as sm
from moss.api import sessions as tmux_api


def test_tree_uses_stable_window_identity_after_reindex(monkeypatch):
    monkeypatch.setattr(tmux_api, "list_tmux_sessions", lambda force=False: [{"name": "mixed"}])
    monkeypatch.setattr(tmux_api, "_tmux_windows_by_session", lambda: {"mixed": [
        {"index": 0, "name": "same", "windowId": "@20", "paneId": "%21"},
        {"index": 1, "name": "same", "windowId": "@10", "paneId": "%11"},
    ]})
    monkeypatch.setattr(tmux_api, "_pane_claude_sessions", lambda: {})
    monkeypatch.setattr(tmux_api, "list_tmux_agent_sessions", lambda user: [
        {"sessionId": "a", "harness": "codex", "tmuxSession": "mixed:0",
         "tmuxWindowId": "@10", "tmuxPaneId": "%11"},
        {"sessionId": "b", "harness": "codex", "tmuxSession": "mixed:1",
         "tmuxWindowId": "@20", "tmuxPaneId": "%21"},
        # An old discovery snapshot must not attach a deleted window to its replacement.
        {"sessionId": "deleted", "harness": "codex", "tmuxSession": "mixed:0",
         "tmuxWindowId": "@99", "tmuxPaneId": "%99"},
    ])
    response = asyncio.run(tmux_api.tmux_tree(Request({"type": "http", "headers": []}), False))
    windows = json.loads(response.body)[0]["windows"]
    assert [w["agent"]["sessionId"] for w in windows] == ["b", "a"]
    assert [w["agent"]["paneId"] for w in windows] == ["%21", "%11"]


def test_codex_same_cwd_and_process_birth_cannot_assign_a_new_thread_to_a_sibling(monkeypatch, tmp_path):
    fresh = "72345678-1234-1234-1234-123456789abc"
    root = tmp_path / "codex" / "sessions"
    root.mkdir(parents=True)
    (root / "new.jsonl").write_text(json.dumps({"type": "session_meta", "payload": {
        "id": fresh, "cwd": "/shared", "timestamp": "1970-01-01T00:03:21Z",
    }}) + "\n" + json.dumps({"type": "event_msg", "timestamp": "1970-01-01T00:03:22Z",
        "payload": {"type": "user_message", "message": "new prompt from A"}}) + "\n")
    for attr in ("_cache", "_cache_time", "_cache_by_id", "_unmapped_targets"):
        monkeypatch.delattr(sm.discover_codex_sessions, attr, raising=False)
    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(root)])
    monkeypatch.setattr(sm, "_codex_thread_models", lambda: {})
    monkeypatch.setattr(sm, "_agent_types_by_tty", lambda: {})
    monkeypatch.setattr(sm, "_codex_id_from_footer", lambda *args: None)
    monkeypatch.setattr(sm, "_codex_pane_has_empty_thread", lambda *args: False)
    monkeypatch.setattr(sm, "_process_tree_pids", lambda pid: [])
    monkeypatch.setattr(sm, "_codex_resume_session_id_from_pid", lambda pid: None)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: {100: 100, 101: 200}[pid])
    monkeypatch.setattr(sm, "_codex_model_from_tmux_footer", lambda target: None)
    monkeypatch.setattr(sm, "codex_status", lambda path: None)

    def run(args, **kwargs):
        if args[:2] == ["tmux", "list-sessions"]:
            return SimpleNamespace(returncode=0, stdout="mixed\t100\t202\tcodex\t\t\t\n")
        if args[:3] == ["tmux", "list-panes", "-a"]:
            stable = "#{window_id}" in args[-1]
            return SimpleNamespace(returncode=0, stdout="\n".join([
                "mixed\tcodex\t/shared\t/dev/pts/100\t100\t0" + ("\t@10\t%11\t0" if stable else ""),
                "mixed\tcodex\t/shared\t/dev/pts/101\t101\t1" + ("\t@20\t%21\t0" if stable else ""),
            ]))
        if args[:2] == ["tmux", "capture-pane"]:
            return SimpleNamespace(returncode=0, stdout="")
        if args[:2] == ["tmux", "show-environment"]:
            return SimpleNamespace(returncode=1, stdout="")
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", run)
    sessions = {s["sessionId"]: s for s in sm.discover_codex_sessions(force_refresh=True)}
    assert sessions[fresh]["inTmux"] is None
    assert sessions[fresh]["alive"] is False
    assert sm.discover_codex_sessions._unmapped_targets == {"mixed:0": "/shared", "mixed:1": "/shared"}


@pytest.mark.parametrize("sid", ["82345678-1234-1234-1234-123456789abc", "tmux:mixed:0"])
def test_terminal_input_uses_the_original_pane_after_indices_change(monkeypatch, sid):
    from moss.services import agent_sessions
    meta = {"sessionId": sid, "harness": "codex", "alive": True,
            "tmuxSession": "mixed:0", "tmuxWindowId": "@10", "tmuxPaneId": "%11"}
    monkeypatch.setattr(agent_sessions, "get_cached_agent_session", lambda *args: meta)
    monkeypatch.setattr(tmux_api, "can_write_session", lambda *args: True)
    sent = []
    monkeypatch.setattr(sm, "_tmux_send", lambda target, text, raw: sent.append((target, text)) or {"success": True})

    async def receive():
        return {"type": "http.request", "body": b'{"text":"/clear"}'}

    request = Request({"type": "http", "headers": [], "query_string": b""}, receive)
    response = asyncio.run(tmux_api.terminal_input(sid, request))
    assert response.status_code == 200
    assert sent == [("%11", "/clear")]


def test_expired_placeholder_cannot_send_to_a_reused_index(monkeypatch):
    from moss.services import agent_sessions
    monkeypatch.setattr(agent_sessions, "get_cached_agent_session", lambda *args: None)
    sent = []
    monkeypatch.setattr(sm, "_tmux_send", lambda *args: sent.append(args) or {"success": True})
    request = Request({"type": "http", "headers": [], "query_string": b""})
    response = asyncio.run(tmux_api.terminal_input("tmux:mixed:0", request))
    assert response.status_code == 400
    assert sent == []


@pytest.mark.parametrize("sid", ["82345678-1234-1234-1234-123456789abc", "tmux:mixed:0"])
def test_codex_message_uses_stable_pane_for_uuid_and_pending_thread(monkeypatch, sid):
    from moss.agent_bridge import builtin
    from moss.agent_bridge.harnesses import codex as codex_mod
    harness = builtin.CodexHarness()
    meta = {"sessionId": sid, "kind": "codex", "alive": True,
            "inTmux": "mixed:0", "tmuxWindowId": "@10", "tmuxPaneId": "%11"}
    session = builtin._session_from_raw(meta, "codex", harness.capabilities)
    monkeypatch.setattr(harness, "get_session", lambda *args: session)
    def fake_discover(force_refresh=False):
        return [meta]
    fake_discover._unmapped_targets = {"mixed:0": "/shared"} if sid.startswith("tmux:") else {}
    fake_discover._target_metadata = {"mixed:0": {"tmuxPaneId": "%11"}}
    monkeypatch.setattr(codex_mod, "discover_codex_sessions", fake_discover)
    monkeypatch.setattr(codex_mod, "get_codex_session_metadata", lambda s: meta if s == sid else None)
    sent = []
    monkeypatch.setattr(codex_mod, "send_tmux_prompt", lambda target, text: sent.append((target, text)) or {"success": True})
    result = harness.send_message(sid, "first new message")
    assert result.success
    assert sent == [("%11", "first new message")]


HTML = (Path(__file__).parents[1] / "moss/static/index.html").read_text()


def js_function(name, async_=False):
    start = HTML.index(f"    {'async ' if async_ else ''}function {name}(")
    return HTML[start:HTML.index("\n    }", start) + 6]


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_chat_keeps_window_after_rename_reindex_and_clear(harness):
    # Use the actual tree-following implementation; the renderer is irrelevant here.
    names = ["sessionMatchesAgent", "chatWindowForSession", "followSelectedTmuxChat"]
    optional = ["tmuxChatTarget", "findTmuxChatWindow"]
    functions = "\n".join(js_function(name) for name in optional if f"function {name}(" in HTML)
    functions += "\n" + "\n".join(js_function(name, name == "followSelectedTmuxChat") for name in names)
    script = r'''
const assert = require('node:assert/strict');
const sessionKind = s => s.harness, sessionKey = s => s.harness + ':' + s.sessionId;
const sessionNodeId = () => '', canonicalUiHarness = s => s;
let sharedViewMode = false, loadTmuxTreeSeq = 1, selectionEpoch = 1, openTmuxWindowSeq = 1;
const tmuxChatLoading = { value: false }, tmuxTree = { value: [] };
const selectedSession = { value: { sessionId: 'a-old', harness: 'HARNESS', alive: true,
  _tmuxChatWindow: { session: 'mixed', index: 0, windowId: '@10', paneId: '%11' } } };
let selected = [], requested = [];
function selectSession(s) { selectedSession.value = s; selectionEpoch++; selected.push(s.sessionId); }
const fetch = async url => {
  requested.push(url);
  const id = url.includes('/b?') ? 'b' : 'a-new';
  return { ok: true, json: async () => ({ sessionId: id, harness: 'HARNESS', alive: true,
    tmuxWindowId: id === 'b' ? '@20' : '@10', tmuxPaneId: id === 'b' ? '%21' : '%11' }) };
};
(async () => {
  // Both windows have the same display name; their indices and session name changed.
  tmuxTree.value = [{ name: 'renamed', windows: [
    { index: 0, name: 'same', windowId: '@20', paneId: '%21', agent: { sessionId: 'b', harness: 'HARNESS', paneId: '%21' } },
    { index: 7, name: 'same', windowId: '@10', paneId: '%11', agent: { sessionId: 'a-new', harness: 'HARNESS', paneId: '%11' } },
  ] }];
  await followSelectedTmuxChat(1, 1, 'HARNESS:a-old');
  assert.deepEqual(selected, ['a-new']);
  assert.equal(selectedSession.value._tmuxChatWindow.session, 'renamed');
  assert.equal(selectedSession.value._tmuxChatWindow.index, 7);
  assert.equal(selectedSession.value._tmuxChatWindow.windowId, '@10');
  assert.ok(!requested.some(url => url.includes('/b?')));
  // Deleting A must not follow B, even if B reuses A's old index and display name.
  tmuxTree.value[0].windows.pop();
  selectedSession.value.sessionId = 'a-old'; selected = []; requested = [];
  await followSelectedTmuxChat(1, selectionEpoch, 'HARNESS:a-old');
  assert.deepEqual(selected, []); assert.deepEqual(requested, []);
  // A different pane in the original window is also a different input target.
  tmuxTree.value[0].windows.push({ index: 7, windowId: '@10', paneId: '%99',
    agent: { sessionId: 'b', harness: 'HARNESS', paneId: '%99' } });
  await followSelectedTmuxChat(1, selectionEpoch, 'HARNESS:a-old');
  assert.deepEqual(selected, []); assert.deepEqual(requested, []);
})().catch(error => { console.error(error); process.exit(1); });
'''.replace("HARNESS", harness)
    result = subprocess.run(["node", "-e", functions + "\n" + script], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
