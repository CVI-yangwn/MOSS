"""Session reset follows the exact live pane without waiting for old caches."""

import asyncio
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from starlette.requests import Request

from moss.api import agent as agent_api
from moss.services import agent_sessions


@pytest.fixture
def discovery(monkeypatch):
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_CACHE", {})
    monkeypatch.setattr(agent_sessions, "_SESSION_ID_CACHE", {})
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_REFRESHING", set())
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_EVENTS", {})
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_HOOK_STAMPS", {})
    monkeypatch.setattr(agent_sessions, "_persist_history_identities", lambda _: None)
    monkeypatch.setattr(agent_sessions, "_DISCOVERY_INITIAL_WAIT_SECONDS", 1)


def test_reset_bypasses_codex_cache_without_refreshing_other_harnesses(discovery, monkeypatch):
    from moss.session_manager import discover_codex_sessions

    monkeypatch.setattr(discover_codex_sessions, "_cache_time", time.time(), raising=False)
    other = (time.monotonic(), [{"sessionId": "other", "harness": "claude"}])
    agent_sessions._DISCOVERY_CACHE.update({"claude": other, "codex": (time.monotonic(), [{"sessionId": "old"}])})
    calls = []

    def discover(harness):
        calls.append(harness)
        assert discover_codex_sessions._cache_time == 0
        return [{"sessionId": "new", "harness": "codex", "alive": True}]

    monkeypatch.setattr(agent_sessions.default_registry, "discover_sessions", discover)
    agent_sessions.refresh_agent_session_cache("codex")

    assert calls == ["codex"]
    assert agent_sessions._DISCOVERY_CACHE["codex"][1][0]["sessionId"] == "new"
    assert agent_sessions._DISCOVERY_CACHE["claude"] == other


def test_hook_rotation_refreshes_a_cache_that_is_still_fresh(discovery, monkeypatch):
    agent_sessions._DISCOVERY_CACHE["claude"] = (time.monotonic(), [{"sessionId": "old"}])
    agent_sessions._DISCOVERY_HOOK_STAMPS["claude"] = 1
    monkeypatch.setattr(agent_sessions, "_session_hook_stamp", lambda _: 2)
    calls = []

    def discover(harness):
        calls.append(harness)
        return [{"sessionId": "new", "harness": "claude", "alive": True}]

    monkeypatch.setattr(agent_sessions.default_registry, "discover_sessions", discover)
    assert agent_sessions._discover_sessions_cached("claude")[0]["sessionId"] == "new"
    assert agent_sessions._discover_sessions_cached("claude")[0]["sessionId"] == "new"
    assert calls == ["claude"]


def test_codex_thread_reference_refreshes_cache_before_a_rollout_exists(discovery, monkeypatch, tmp_path):
    from moss.session_manager import discover_codex_sessions

    references = tmp_path / 'tui-thread-reference-capabilities'
    references.mkdir()
    monkeypatch.setattr(discover_codex_sessions, '_scanned_homes', [str(tmp_path)], raising=False)
    monkeypatch.setattr(discover_codex_sessions, '_cache_time', time.time(), raising=False)
    agent_sessions._DISCOVERY_CACHE['codex'] = (time.monotonic(), [{'sessionId': 'old'}])
    agent_sessions._DISCOVERY_HOOK_STAMPS['codex'] = agent_sessions._session_hook_stamp('codex')
    previous_stamp = references.stat().st_mtime_ns
    (references / 'new-thread').touch()
    # A test can create both entries within one filesystem timestamp tick.
    os.utime(references, ns=(previous_stamp + 1_000_000_000, previous_stamp + 1_000_000_000))
    calls = []

    def discover(harness):
        calls.append(harness)
        assert discover_codex_sessions._cache_time == 0
        return [{'sessionId': 'tmux:worker:1', 'harness': 'codex', 'alive': True}]

    monkeypatch.setattr(agent_sessions.default_registry, 'discover_sessions', discover)
    assert agent_sessions._discover_sessions_cached('codex')[0]['sessionId'] == 'tmux:worker:1'
    assert calls == ['codex']


def test_command_refresh_joins_an_existing_background_scan(discovery, monkeypatch):
    started, release = threading.Event(), threading.Event()
    calls = []

    def discover(harness):
        calls.append(harness)
        started.set()
        assert release.wait(2)
        return [{"sessionId": "new", "harness": harness}]

    monkeypatch.setattr(agent_sessions.default_registry, "discover_sessions", discover)
    agent_sessions._ensure_discovery_refresh("codex", "codex")
    assert started.wait(1)
    joined = threading.Event()
    ensure = agent_sessions._ensure_discovery_refresh

    def join(*args):
        result = ensure(*args)
        joined.set()
        return result

    monkeypatch.setattr(agent_sessions, "_ensure_discovery_refresh", join)
    waiter = threading.Thread(target=agent_sessions.refresh_agent_session_cache, args=("codex",))
    waiter.start()
    assert joined.wait(1)
    release.set()
    waiter.join(2)
    assert not waiter.is_alive()
    assert calls == ["codex"]
    assert agent_sessions._DISCOVERY_CACHE["codex"][1][0]["sessionId"] == "new"


def test_force_refresh_requires_a_single_valid_harness(monkeypatch):
    calls = []
    monkeypatch.setattr(agent_sessions, "refresh_agent_session_cache", calls.append)
    request = Request({"type": "http", "headers": []})
    for harness in ("", "missing-harness"):
        response = asyncio.run(agent_api.list_sessions(request, True, harness, True))
        assert response.status_code == 400
    assert calls == []


HTML = (Path(__file__).parents[1] / "moss/static/index.html").read_text()


def js_function(name, async_=False):
    marker = f"    {'async ' if async_ else ''}function {name}("
    start = HTML.index(marker)
    return HTML[start:HTML.index("\n    }", start) + 6]


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_placeholder_upgrade_requires_the_same_codex_window():
    script = "\n".join([
        "const assert = require('node:assert/strict');",
        "const sessionKind = s => s.harness;",
        js_function("sameLiveSessionTarget"),
        "const old = { sessionId: 'tmux:codex:society_2:7', harness: 'codex', "
        "inTmux: 'society_2:7', tmuxWindowId: '@219', tmuxPaneId: '%220' };",
        "const current = { sessionId: 'new', harness: 'codex', inTmux: 'society_2:7', "
        "tmuxWindowId: '@219', tmuxPaneId: '%220' };",
        "assert.equal(sameLiveSessionTarget(old, current), true);",
        "assert.equal(sameLiveSessionTarget(old, { ...current, inTmux: 'society_2:6', "
        "tmuxWindowId: '@215', tmuxPaneId: '%216' }), false);",
        "assert.equal(sameLiveSessionTarget(old, { ...current, tmuxPaneId: '%999' }), false);",
    ])
    subprocess.run(["node", "-e", script], check=True)


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_old_codex_chat_is_readonly_while_same_pane_fork_identity_is_pending():
    start = HTML.index("    const selectedSessionCanWrite = computed(() => {")
    declaration = HTML[start:HTML.index("\n    });", start) + 7]
    script = "\n".join([
        "const assert = require('node:assert/strict');",
        "let current = { alive: false, _followLiveIdentity: true, tmuxPaneId: '%236' };",
        "const selectedSession = { get value() { return current; } };",
        "const computed = fn => ({ get value() { return fn(); } });",
        declaration,
        "assert.equal(selectedSessionCanWrite.value, false);",
        "current = { ...current, alive: true };",
        "assert.equal(selectedSessionCanWrite.value, true);",
        "current = { alive: false, sessionId: 'archived-history' };",
        "assert.equal(selectedSessionCanWrite.value, true);",
    ])
    subprocess.run(["node", "-e", script], check=True)


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize('harness', ['claude', 'codex'])
def test_frontend_follows_reset_even_when_old_uuid_remains_in_history(harness):
    functions = "\n".join([
        js_function("rotatedLiveSession"),
        js_function("loadSessions", True),
    ])
    script = r'''
const assert = require('node:assert/strict');
let selectionEpoch = 0, loadSessionsSeq = 0, _sessionsSnapshotLoaded = false, chatMessagesKey = '', lastServerDigest = '', lastServerCount = 0;
const sessionKind = s => s.harness, sessionKey = s => s.harness + ':' + s.sessionId;
const sessionHistoryKey = sessionKey;
const selectedSession = { value: null }, sessions = { value: [] }, codexSessions = { value: [] };
const loadingSessions = { value: false }, chatMessages = { value: [] }, historyCache = new Map();
const sharedViewMode = false, embedMode = false, deepLinkShareToken = '', deepLinkSessionId = '', deepLinkHarness = '';
const pollAlertEvents = () => {};
let deepLinkConsumed = true, selected = [], polls = [], snapshot, resolveFetch;
const _LS_SELECTED = '', _LS_SESSIONS = '', _lsSet = () => {}, requestHistoryPoll = () => {};
const sameLiveSessionTarget = () => false;
function selectSession(s) { selected.push(s.sessionId); selectedSession.value = s; selectionEpoch++; }
let fetch = async url => { polls.push(url); return { ok: true, json: async () => snapshot }; };
const old = { sessionId: 'old', harness: 'claude', alive: true, pid: 123, inTmux: 'worker:0.0', cwd: '/shared' };
const fresh = { ...old, sessionId: 'new' };
(async () => {
  selectedSession.value = old;
  snapshot = [{ ...old, alive: false }, fresh];
  await loadSessions();
  assert.equal(selectedSession.value.sessionId, 'new');
  // The new rollout may appear one poll after the old id becomes history-only.
  selectedSession.value = old; selected = [];
  snapshot = [{ ...old, alive: false }];
  await loadSessions();
  snapshot = [{ ...old, alive: false }, fresh];
  await loadSessions();
  assert.deepEqual(selected, ['new']);
  // Reading an archived conversation must not redirect to the current pane.
  selectedSession.value = { ...old, alive: false }; selected = [];
  await loadSessions();
  assert.deepEqual(selected, []);
  // Same directory or another pane/process is never enough to follow.
  for (const wrong of [{ ...fresh, inTmux: 'worker:1.0' }, { ...fresh, pid: 456 }, { ...fresh, harness: 'codex' }]) {
    selectedSession.value = old; selected = [];
    snapshot = [{ ...old, alive: false }, wrong];
    await loadSessions();
    assert.deepEqual(selected, []);
  }
  // A targeted fast refresh preserves the other agent's rows.
  // A stable window binding has one authority: the window tree. A personal
  // list with the same stale pid/target must not replace its selected UUID.
  selectedSession.value = { ...old, _tmuxChatWindow: { session: 'worker', index: 0, windowId: '@10' } };
  selected = []; snapshot = [{ ...old, alive: false }, fresh];
  await loadSessions();
  assert.deepEqual(selected, []);
  assert.equal(selectedSession.value.sessionId, 'old');
  selectedSession.value = old;
  const other = { sessionId: 'other', harness: 'codex' };
  sessions.value = [old, other]; snapshot = [fresh];
  await loadSessions({ forceRefresh: true, harness: 'claude' });
  assert.ok(polls.at(-1).includes('harness=claude&force_refresh=true'));
  assert.ok(sessions.value.includes(other));
  // Switching manually while a response is in flight wins over auto-follow.
  selectedSession.value = old; selected = [];
  fetch = () => new Promise(resolve => { resolveFetch = resolve; });
  const pending = loadSessions();
  selectedSession.value = other; selectionEpoch++;
  resolveFetch({ ok: true, json: async () => [fresh] });
  await pending;
  assert.equal(selectedSession.value.sessionId, 'other');
  assert.deepEqual(selected, []);
})().catch(error => { console.error(error); process.exit(1); });
'''
    if harness == 'codex':
        script = script.replace('claude', 'HARNESS').replace("'codex'", "'claude'").replace('HARNESS', 'codex')
    result = subprocess.run(["node", "-e", functions + "\n" + script], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_reset_retries_stop_after_rotation_manual_selection_or_deadline():
    script = r'''
const assert = require('node:assert/strict');
let sessionRotationRefreshTimer = null, selectionEpoch = 1, now = 0, calls = [];
const selectedSession = { value: { sessionId: 'old', harness: 'claude' } };
const sessionKey = s => s.harness + ':' + s.sessionId, sessionKind = s => s.harness;
const document = { visibilityState: 'visible' };
Date.now = () => now;
const setTimeout = (fn, delay) => ({ fn, delay }), clearTimeout = () => {};
let loadSessions = async options => { calls.push(options); };
let treeLoads = 0;
const loadTmuxTree = async force => { assert.equal(force, true); treeLoads++; };
let historyLoads = 0;
const loadHistory = async () => { historyLoads++; };
(async () => {
  refreshAfterSessionReset('claude:old', 1);
  assert.equal(sessionRotationRefreshTimer.delay, 300);
  await sessionRotationRefreshTimer.fn();
  assert.deepEqual(calls, [{ forceRefresh: true, harness: 'claude' }]);
  assert.equal(historyLoads, 1);
  assert.equal(treeLoads, 1);
  assert.equal(sessionRotationRefreshTimer.delay, 700);
  const retry = sessionRotationRefreshTimer;
  selectedSession.value = { sessionId: 'new', harness: 'claude' };
  await retry.fn();
  assert.equal(calls.length, 1);
  assert.equal(historyLoads, 1);
  selectedSession.value = { sessionId: 'old', harness: 'claude' };
  selectionEpoch++;
  await retry.fn();
  assert.equal(calls.length, 1);
  refreshAfterSessionReset('claude:old', 2);
  const last = sessionRotationRefreshTimer;
  now = 16000;
  await last.fn();
  assert.equal(sessionRotationRefreshTimer, last);
  document.visibilityState = 'hidden';
  await last.fn();
  assert.equal(calls.length, 2);
  assert.equal(historyLoads, 2);
})().catch(error => { console.error(error); process.exit(1); });
'''
    result = subprocess.run(["node", "-e", js_function("refreshAfterSessionReset") + "\n" + script], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
@pytest.mark.parametrize('harness', ['claude', 'codex'])
def test_chat_follows_exact_tree_window_when_new_id_is_not_in_personal_list(harness):
    functions = "\n".join([
        js_function("tmuxChatTarget"), js_function("findTmuxChatWindow"),
        js_function("sessionMatchesAgent"), js_function("sessionForTreeAgent"),
        js_function("chatWindowForSession"), js_function("followSelectedTmuxChat", True),
        js_function("loadTmuxTree", True), js_function("openTmuxWindow", True),
        js_function("refreshAfterSessionReset"),
    ])
    script = r'''
const assert = require('node:assert/strict');
const ref = value => ({ value });
const sessionKind = s => s.harness, sessionKey = s => s ? s.harness + ':' + s.sessionId : '';
const sessionNodeId = s => s?.fleetNodeId || s?.nodeId || '', canonicalUiHarness = s => s;
let sharedViewMode = false, selectionEpoch = 0, loadTmuxTreeSeq = 0, openTmuxWindowSeq = 0;
let sessionRotationRefreshTimer = null, pendingDetail, detailStatus = 200, detailPayload;
const tmuxTree = ref([]), tmuxTreeLoading = ref(false), tmuxTreeError = ref('');
const tmuxChatLoading = ref(false), tmuxChatError = ref(''), selectedTmuxWindow = ref(null);
const selectedSession = ref(null), selectedTmuxSession = ref(null), tmuxWindowFrameKey = ref(0);
const sessions = ref([]), codexSessions = ref([]), groupMemberSessions = ref([]);
const document = { visibilityState: 'visible' }, selected = [], requests = [];
const setTimeout = (fn, delay) => ({ fn, delay }), clearTimeout = () => {};
const closeTmuxWindow = () => { selectedTmuxWindow.value = null; };
function selectSession(s) { selectedSession.value = s; selectionEpoch++; selected.push(s.sessionId); }
let listLoads = 0, historyLoads = 0;
const loadSessions = async () => { listLoads++; }, loadHistory = async () => { historyLoads++; };
const old = { sessionId: 'old', harness: 'claude', alive: true, pid: 0, tmuxSession: 'mixed', cwd: '/shared' };
const fresh = { ...old, sessionId: 'new' };
const sibling = { ...old, sessionId: 'sibling' };
const makeTree = (id, harness = 'claude') => [{ name: 'mixed', windows: [
  { index: 0, cwd: '/shared', agent: { sessionId: 'sibling', harness: 'claude' } },
  { index: 1, cwd: '/shared', agent: { sessionId: id, harness } },
] }];
let treeSnapshot = makeTree('old');
let fetch = async url => {
  requests.push(url);
  if (url.startsWith('/api/tmux/tree')) return { ok: true, json: async () => treeSnapshot };
  if (pendingDetail) return pendingDetail;
  return { ok: detailStatus === 200, status: detailStatus, json: async () => detailPayload || fresh };
};
(async () => {
  // A sidebar Chat can be readable but completely absent from personal lists.
  tmuxTree.value = treeSnapshot;
  detailPayload = old;
  await openTmuxWindow(treeSnapshot[0], treeSnapshot[0].windows[1]);
  assert.equal(selectedSession.value.sessionId, 'old');
  assert.deepEqual(selectedSession.value._tmuxChatWindow, { session: 'mixed', index: 1 });
  sessions.value = [{ ...old, alive: false, tmuxSession: '' }];
  selectedSession.value = { ...selectedSession.value, alive: false, tmuxSession: '' };
  treeSnapshot = makeTree('new'); detailPayload = fresh;
  const epoch = selectionEpoch;
  refreshAfterSessionReset('claude:old', epoch);
  await sessionRotationRefreshTimer.fn();
  assert.equal(selectedSession.value.sessionId, 'new');
  assert.equal(listLoads, 0); // tree switches before a filtered list can interfere
  assert.equal(historyLoads, 0); // selectSession owns the new history load
  assert.deepEqual(selectedSession.value._tmuxChatWindow, { session: 'mixed', index: 1 });
  assert.deepEqual(selected, ['old', 'new']);
  assert.ok(requests.includes('/api/agent/sessions/new?harness=claude'));
  assert.equal(sessions.value.some(s => s.sessionId === 'new'), false);
  // Archived, ambiguous bare-name, headless, fleet and frozen share selections stay put.
  for (const session of [
    { ...old, alive: false }, { ...old, tmuxSession: '' }, old,
    { ...old, tmuxSession: 'mixed:1.0', fleetNodeId: 'remote' },
    { ...old, tmuxSession: 'mixed:1.0', shareFrozen: true },
  ]) {
    selectedSession.value = session; selected.length = 0;
    await loadTmuxTree(true);
    assert.deepEqual(selected, []);
  }
  // An exact pane supports direct links and missing PID. Never use a sibling's cwd.
  selectedSession.value = { ...old, tmuxSession: 'mixed:1.0' };
  await loadTmuxTree(true);
  assert.equal(selectedSession.value.sessionId, 'new');
  for (const kind of ['codex', null]) {
    selectedSession.value = { ...old, _tmuxChatWindow: { session: 'mixed', index: 1 } };
    selected.length = 0;
    treeSnapshot = makeTree('new', kind);
    await loadTmuxTree(true);
    assert.deepEqual(selected, []);
  }
  // Failed/unauthorized or mismatched detail is not accepted as a new Chat.
  treeSnapshot = makeTree('new');
  for (const status of [403, 404, 503]) {
    selectedSession.value = { ...old, tmuxSession: 'mixed:1.0' }; selected.length = 0;
    detailStatus = status;
    await loadTmuxTree(true);
    assert.deepEqual(selected, []);
  }
  detailStatus = 200; detailPayload = { ...fresh, sessionId: 'wrong', continuedFrom: 'new' };
  selectedSession.value = { ...old, tmuxSession: 'mixed:1.0' };
  await loadTmuxTree(true);
  assert.equal(selectedSession.value.sessionId, 'old');
  // Changing Chat while its detail request runs wins over automatic following.
  detailPayload = fresh;
  let resolveDetail;
  pendingDetail = new Promise(resolve => { resolveDetail = resolve; });
  const pending = loadTmuxTree(true);
  await new Promise(resolve => setImmediate(resolve));
  selectSession(sibling);
  resolveDetail({ ok: true, json: async () => fresh });
  await pending;
  assert.equal(selectedSession.value.sessionId, 'sibling');
  // A sidebar click has priority from its start, before detail/selection finishes.
  selectedSession.value = { ...old, tmuxSession: 'mixed:1.0' };
  pendingDetail = new Promise(resolve => { resolveDetail = resolve; });
  const originalFetch = fetch;
  let resolveManual;
  const manualDetail = new Promise(resolve => { resolveManual = resolve; });
  fetch = url => url.includes('/sibling?') ? manualDetail : originalFetch(url);
  const following = loadTmuxTree(true);
  await new Promise(resolve => setImmediate(resolve));
  const opening = openTmuxWindow(treeSnapshot[0], treeSnapshot[0].windows[0]);
  resolveDetail({ ok: true, json: async () => fresh });
  await following;
  assert.equal(selectedSession.value.sessionId, 'old');
  resolveManual({ ok: true, json: async () => sibling });
  await opening;
  assert.equal(selectedSession.value.sessionId, 'sibling');
  fetch = originalFetch;
  // Reading a fixed shared view never follows the host's current window.
  pendingDetail = null; sharedViewMode = true;
  selectedSession.value = { ...old, tmuxSession: 'mixed:1.0' };
  await loadTmuxTree(true);
  assert.equal(selectedSession.value.sessionId, 'old');
})().catch(error => { console.error(error); process.exit(1); });
'''
    if harness == 'codex':
        script = script.replace('claude', 'HARNESS').replace("'codex'", "'claude'").replace('HARNESS', 'codex')
    result = subprocess.run(["node", "-e", functions + "\n" + script], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_empty_history_clears_same_uuid_without_a_sidebar_reselect():
    names = (
        "messagePlainText", "isSameUserText", "hasServerIdentity", "imagePromptText",
        "isSameLocalEcho", "messageTimeValue", "stableSortByTimestamp", "messageMergeKey",
        "normalizeHistoryMessages", "findLocalUserEchoIndex", "mergeHistoryTail", "_serverDigest",
    )
    functions = "\n".join(js_function(name) for name in names)
    functions += "\n" + js_function("pollNewMessages", True)
    script = r'''
const assert = require('node:assert/strict');
const selectedSession = { value: { sessionId: 'same-id', harness: 'claude' } };
const sessionKey = s => s.harness + ':' + s.sessionId, sessionHistoryKey = sessionKey;
const localAgentSessionId = s => s.sessionId;
let selectionEpoch = 0, historyLoadSeq = 0, historyPollInFlight = false;
let pendingHistoryPollKey = '', lastHistoryPollAt = 0, fastPollUntil = 0;
let chatMessagesKey = 'claude:same-id', lastServerDigest = 'old-digest', lastServerCount = 2;
const document = { visibilityState: 'visible' }, POLL_FAST_MS = 1500, POLL_IDLE_MS = 5000;
const loadingHistory = { value: false }, chatRenderMode = { value: 'chat' };
const chatMessages = { value: [] }, historyError = { value: null }, historyTruncated = { value: false };
const hasMoreHistory = { value: true }, historyCache = new Map(), seenUuids = new Set();
const _lsSet = () => {}, _LS_MESSAGES = '', _LS_MESSAGES_KEY = '', _LS_SELECTED = '';
const pollHistoryPageSize = 50, agentHistoryUrl = () => '/history', nextTick = async () => {};
const scrollToBottom = () => {}, requestHistoryPoll = () => {}, setStatus = () => {};
const describeHistoryFailure = () => ({});
let _tmuxActivity = '', snapshot, ok = true;
const fetch = async () => ({ ok, status: ok ? 200 : 503, json: async () => snapshot });
const old = [
  { role: 'user', content: 'previous prompt', uuid: 'old-user' },
  { role: 'assistant', content: 'previous answer', uuid: 'old-answer' },
];
const empty = { success: true, sessionId: 'same-id', messages: [], hasMore: false };
(async () => {
  chatMessages.value = old;
  snapshot = empty;
  await pollNewMessages(true);
  assert.deepEqual(chatMessages.value, []);
  assert.deepEqual(historyCache.get('claude:same-id'), []);
  assert.equal(hasMoreHistory.value, false);
  assert.equal(lastServerCount, 0);
  // A previous empty digest must not let stale cached/streamed messages linger.
  chatMessages.value = old;
  lastServerDigest = '0';
  await pollNewMessages(true);
  assert.deepEqual(chatMessages.value, []);
  // Keep an unacknowledged send while removing the server's old transcript.
  const pending = { role: 'user', content: 'new prompt', uuid: 'local:new', _localSent: true };
  chatMessages.value = [...old, pending];
  await pollNewMessages(true);
  assert.deepEqual(chatMessages.value, [pending]);
  // Empty pages with earlier history and unsuccessful reads cannot wipe chat.
  chatMessages.value = old; lastServerDigest = 'old-digest';
  snapshot = { ...empty, hasMore: true };
  await pollNewMessages(true);
  assert.deepEqual(chatMessages.value, old);
  ok = false; snapshot = { error: 'temporarily unavailable' };
  await pollNewMessages(true);
  assert.deepEqual(chatMessages.value, old);
  // The ordinary clear marker still replaces the pre-clear transcript.
  ok = true; lastServerDigest = 'old-digest';
  const marker = { role: 'user', content: '/clear — 上下文已清空', uuid: 'clear-marker', contextReset: true };
  snapshot = { ...empty, messages: [marker] };
  await pollNewMessages(true);
  assert.deepEqual(chatMessages.value, [marker]);
})().catch(error => { console.error(error); process.exit(1); });
'''
    result = subprocess.run(["node", "-e", functions + "\n" + script], text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
