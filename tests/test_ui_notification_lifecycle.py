"""Notifications survive background browser tabs and non-chat application tabs."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = (Path(__file__).parents[1] / 'moss/static/index.html').read_text()
pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='node is required')


def fn(name):
    match = re.search(r'^    (?:async )?function ' + re.escape(name) + r'\(', HTML, re.M)
    assert match, name
    start = match.start()
    first_end = HTML.index('\n', start)
    if HTML[start:first_end].endswith('}'):
        return HTML[start:first_end]
    return HTML[start:HTML.index('\n    }', start) + len('\n    }')]


BASE = r'''
const assert = require('node:assert/strict');
const ref = value => ({ value });
const selectedSession = ref(null), selectedTmuxWindow = ref(null), selectedTmuxSession = ref(null);
const mainTab = ref('chat'), pdfReader = { active: false }, subagentView = ref(null);
const chatSplit = ref(null), isNarrowScreen = ref(false), alertPops = ref([]);
let sharedViewMode = false, embedMode = false, focused = true;
const document = { hidden: false, visibilityState: 'visible', hasFocus: () => focused };
const window = { focus() {} }, managedPollers = [], requests = [], nativeNotifications = [];
const sameSession = (a, b) => sessionKey(a) === sessionKey(b);
const alertPrefs = { pop: true, sound: true, system: true }, _alertCanSystem = true;
const _ALERT_LABEL = { 'session.completed': 'done', 'session.waiting': 'waiting' };
const _alertTimers = new Map();
const _presenceClientId = 'tab-test';
const _DESKTOP_ACTIVE_WINDOW_MS = 60 * 1000;
const _isMobileBrowser = false;
let _lastDesktopActivityAt = Date.now(), _lastPresenceReportAt = 0, _desktopActiveSent = false;
let _viewingSent = '', _alertSince = null, _alertPollActive = false, _alertPollQueued = false, _alertSyncSessionsTimer = null, beeps = 0;
const orchOpen = ref(false), orchSelectedLinkBrickId = ref('');
const loadOrchestratorData = () => {}, loadSessions = () => {}, loadTmuxTree = () => {};
const _alertBeep = () => { beeps++; }, clearTimeout = () => {};
const setInterval = (fn, ms) => ({ fn, ms }), clearInterval = () => {};
const Notification = class { constructor(title, options) { nativeNotifications.push({ title, options }); } };
Notification.permission = 'granted';
const alertPopOpen = () => {}, agentHistoryUrl = () => '/history';
const alertStackExpanded = ref(false);
const _scheduleAlertAutoClose = () => {};
const current = { sessionId: 'current', harness: 'codex' };
const event = (id, sid = 'current', timestamp = 11) => ({
  id, type: 'session.completed', sessionId: sid, harness: 'codex', timestamp,
  summary: '任务完成。', cwdShort: 'fixture',
});
let fetch = async (url, options) => {
  requests.push({ url, body: options?.body ? JSON.parse(options.body) : null });
  return { ok: true, json: async () => [] };
};
'''


def run_js(tmp_path, script):
    helpers = [
        'sessionKind', 'sessionKey', 'sessionNodeId', 'canonicalUiHarness', 'notificationTarget', 'notificationMatches',
        'displayedAlertSessions', 'visibleAlertSessions', 'desktopPresenceState', 'reportViewing', 'alertPopClose', 'dismissAlertsForSeen',
        '_alertEvent', 'pollAlertEvents', 'managedPoll', '_syncSessionsAfterAlert',
    ]
    path = tmp_path / 'lifecycle.cjs'
    path.write_text(BASE + '\n' + '\n'.join(fn(name) for name in helpers)
                    + '\n(async () => {\n' + script
                    + '\n})().catch(error => { console.error(error); process.exit(1); });')
    result = subprocess.run(['node', str(path)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_background_notification_poller_runs_and_survives_a_long_gap(tmp_path):
    run_js(tmp_path, r'''
selectedSession.value = current;
document.hidden = true; document.visibilityState = 'hidden'; focused = false;
_alertSince = 10;
let pending = [event('first')], displayRefreshes = 0;
fetch = async url => {
  requests.push({ url });
  const query = new URL(url, 'http://fixture').searchParams;
  assert.equal(query.get('limit'), '500');
  return { ok: true, json: async () => pending.filter(e => e.timestamp > Number(query.get('since'))) };
};
const display = managedPoll(async () => { displayRefreshes++; }, 1000);
const alerts = managedPoll(pollAlertEvents, 3000, { runWhenHidden: true });
await display.tick(); await alerts.tick();
assert.equal(displayRefreshes, 0);
assert.deepEqual(alertPops.value.map(a => a.id), ['first']);
assert.equal(nativeNotifications.length, 1);
assert.equal(nativeNotifications[0].options.requireInteraction, true);
assert.equal(_alertSince, 11);
// Simulate a throttled/suspended browser for far longer than the old 20s reset.
Date.now = () => 90000;
pending.push(event('second', 'another', 60));
await alerts.tick();
assert.deepEqual(alertPops.value.map(a => a.id), ['second', 'first']);
assert.ok(requests.every(r => !r.url.includes('limit=1')));
assert.equal(_alertSince, 60);
await alerts.tick();
assert.equal(beeps, 2);
assert.equal(nativeNotifications.length, 2);
// A disabled conditional poll still stays disabled in the background.
const disabled = managedPoll(async () => { throw new Error('must not run'); }, 1,
  { runWhenHidden: true, when: () => false });
await disabled.tick();
''')


@pytest.mark.parametrize('tab', ['settings', 'files', 'rooms', 'queue'])
def test_other_application_tabs_keep_current_session_alerts_and_do_not_retract_them(tmp_path, tab):
    run_js(tmp_path, f'''
selectedSession.value = current; mainTab.value = {tab!r};
_alertEvent(event('done'));
assert.equal(alertPops.value.length, 1);
dismissAlertsForSeen();
assert.equal(alertPops.value.length, 1);
assert.ok(requests.every(r => !r.body.sessionIds.includes('current')));
requests.length = 0;
mainTab.value = 'chat';
dismissAlertsForSeen();
assert.equal(alertPops.value.length, 0);
assert.deepEqual(requests[0].body.sessionIds, ['current']);
assert.equal(requests[0].body.harness, 'codex');
''')


def test_focus_and_visibility_do_not_mark_an_unseen_chat_as_seen(tmp_path):
    run_js(tmp_path, r'''
selectedSession.value = current;
for (const state of ['hidden', 'reader', 'subagent', 'terminal']) {
  document.hidden = state === 'hidden'; focused = true;
  pdfReader.active = state === 'reader'; subagentView.value = state === 'subagent' ? 'child' : null;
  selectedTmuxWindow.value = state === 'terminal' ? { session: 'shell', index: 0 } : null;
  alertPops.value = []; requests.length = 0;
  _alertEvent(event(state));
  assert.equal(alertPops.value.length, 1, state);
  dismissAlertsForSeen();
  assert.equal(alertPops.value.length, 1, state);
  assert.ok(requests.every(r => !r.body.sessionIds.includes('current')), state);
}
// Unfocused but visible (e.g. focus inside embedded terminal/split iframe):
// visibleAlertSessions() respects hasFocus(), while displayedAlertSessions() suppresses redundant in-page popups.
document.hidden = false; focused = false; pdfReader.active = false;
subagentView.value = null; selectedTmuxWindow.value = null;
assert.deepEqual(visibleAlertSessions(), []);
assert.equal(displayedAlertSessions().length, 1);
alertPops.value = [];
_alertEvent(event('unfocused'));
assert.equal(alertPops.value.length, 0);
focused = true;
alertPops.value = [];
_alertEvent(event('visible'));
assert.equal(alertPops.value.length, 0);
''')


def test_only_a_visible_split_chat_is_seen_and_reports_its_own_harness(tmp_path):
    run_js(tmp_path, r'''
selectedSession.value = current;
chatSplit.value = { sid: 'split', harness: 'claude' };
reportViewing();
assert.deepEqual(
  requests.map(r => ({ sessionIds: r.body.sessionIds, harness: r.body.harness })),
  [
    { sessionIds: ['current'], harness: 'codex' },
    { sessionIds: ['split'], harness: 'claude' },
  ]
);
assert.equal(visibleAlertSessions().length, 2);
isNarrowScreen.value = true;
assert.equal(visibleAlertSessions().length, 1);
focused = false;
assert.deepEqual(visibleAlertSessions(), []);
''')


def test_alert_cursor_initializes_once_and_inflight_or_failed_requests_do_not_lose_events(tmp_path):
    run_js(tmp_path, r'''
let resolve;
fetch = url => { requests.push({url}); return new Promise(r => {resolve = r;}); };
const pending = pollAlertEvents();
await pollAlertEvents();
assert.equal(requests.length, 1);
resolve({ok:true,json:async()=>[{timestamp:10}]});
await pending;
assert.equal(_alertSince, 10);
fetch = async url => ({ok:false});
await pollAlertEvents();
assert.equal(_alertSince, 10);
assert.equal(_alertPollActive, false);
mainTab.value = 'settings';
fetch = async url => ({ok:true,json:async()=>[event('retry', 'another', 15)]});
await pollAlertEvents();
assert.equal(_alertSince, 15);
assert.equal(alertPops.value[0].id, 'retry');
''')
