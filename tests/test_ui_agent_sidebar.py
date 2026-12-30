"""Run shipped sidebar logic against mixed-agent and multi-window data."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

HTML = (Path(__file__).parents[1] / 'moss/static/index.html').read_text()
pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='node is required')


def fn(name):
    match = re.search(r'^    (?:async )?function ' + name + r'\(', HTML, re.M)
    assert match, name
    start = match.start()
    line_end = HTML.index('\n', start)
    if HTML[start:line_end].endswith('}'):
        return HTML[start:line_end]
    return HTML[start:HTML.index('\n    }\n', start) + len('\n    }')]



def computed(name):
    start = HTML.index(f'    const {name} = computed(')
    return HTML[start:HTML.index('\n    });', start) + len('\n    });')]


BASE = '''
const assert = require('node:assert/strict');
const ref = value => ({value});
const computed = getter => ({get value() { return getter(); }});
const sessions = ref([]), codexSessions = ref([]), groupMemberSessions = ref([]);
const tmuxSessions = ref([]), sidebarTab = ref('claude'), searchQuery = ref('');
const selectedSession = ref(null), selectedTmuxSession = ref(null), selectedTmuxWindow = ref(null);
const sessionScope = ref('all'), showSidebar = ref(true), tmuxTree = ref([]), tmuxTreeFilter = ref('');
const selectedNodeAllowsSession = () => true, selectedNodeAllowsLocalTmux = () => true;
const isArchivedSession = () => false, sessionGroupOf = () => null, isPinnedSession = () => false;
const toEpochSeconds = x => Number(x) || Date.parse(x) / 1000 || 0;
const toEpochMs = x => toEpochSeconds(x) * 1000;
const selectSession = session => { selectedSession.value = session; };
let selectionEpoch = 0, openTmuxWindowSeq = 0, ws = null, _sessionsSnapshotLoaded = false;
const embedMode = false, pollAlertEvents = () => {};
const closeCanvas = () => {};
const tmuxChatLoading = ref(false), tmuxChatError = ref(''), tmuxWindowFrameKey = ref(0), chatMessages = ref([]);
const window = {matchMedia: () => ({matches:false})};
const _LS_SELECTED = 'selected', _lsSet = () => {};
const deepLinkError = ref('');
const showToast = () => {}, cleanPreview = x => x, sessionAttentionLabel = () => '';
'''
HELPERS = ['isPiHarness', 'canonicalUiHarness', 'sessionKind', 'sessionKey', 'sessionNodeId',
           'sessionPaneName', 'sameTmuxName', 'findAgentForTmuxRow', 'rowSessionSource',
           'sessionRowTitle', 'looseRowForSession', 'sessionMatchesAgent', 'sessionForTreeAgent',
           'tmuxChatTarget', 'findTmuxChatWindow']


def run_js(tmp_path, script, extra=()):
    path = tmp_path / 'sidebar.cjs'
    path.write_text(BASE + '\n' + '\n'.join(fn(name) for name in HELPERS)
                    + '\n' + '\n'.join(extra)
                    + '\n(async () => {\n' + script + '\n})().catch(e => { console.error(e); process.exit(1); });')
    proc = subprocess.run(['node', str(path)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize('harness', ['claude', 'codex', 'dell-pi', 'agy', 'hermes'])
def test_all_agents_keep_every_window_and_headless_session(tmp_path, harness):
    run_js(tmp_path, f'''
sidebarTab.value = {json.dumps(harness)};
const h = sidebarTab.value;
sessions.value = [
  {{sessionId:'one', harness:h, alive:true, inTmux:'mixed:1.0'}},
  {{sessionId:'two', harness:h, alive:true, inTmux:'mixed:2.0'}},
  {{sessionId:'headless', harness:h, alive:true, headless:true}},
  {{sessionId:'other', harness:'other-agent', alive:true, inTmux:'mixed:0.0'}},
];
tmuxSessions.value = [{{name:'mixed', agentType:'claude'}}];
codexSessions.value = sessions.value.filter(s => s.harness === 'codex');
assert.deepEqual(filteredTmuxSessions.value.map(rowSessionSource).map(s => s.sessionId).sort(), ['headless','one','two']);
assert.equal(filteredTmuxSessions.value.find(r => rowSessionSource(r).sessionId === 'two').name, 'mixed:2');
''', [computed('filteredTmuxSessions')])


@pytest.mark.parametrize('harness', ['claude', 'codex', 'agy'])
def test_search_uses_enriched_metadata_and_keeps_history(tmp_path, harness):
    run_js(tmp_path, f'''
sidebarTab.value = {json.dumps(harness)};
const session = {{sessionId:'thread-1234', harness:sidebarTab.value, alive:true, inTmux:'work:2.0',
  _customName:'Release planning', lastUserMessage:'Fix the regression'}};
sessions.value = [session, {{sessionId:'old-thread', harness:sidebarTab.value, hasHistory:true,
  alive:false, title:'Archived investigation'}}];
codexSessions.value = sessions.value.filter(s => s.harness === 'codex');
tmuxSessions.value = [{{name:'work', agentType:sidebarTab.value, cwd:'/project'}}];
for (const query of ['  RELEASE  ', 'regression', 'thread-1234']) {{
  searchQuery.value = query;
  assert.deepEqual(filteredTmuxSessions.value.map(rowSessionSource).map(s => s.sessionId), ['thread-1234']);
}}
searchQuery.value = 'investigation';
assert.deepEqual(filteredTmuxSessions.value.map(rowSessionSource).map(s => s.sessionId), ['old-thread']);
''', [computed('filteredTmuxSessions')])


def test_codex_click_and_split_preserve_exact_session_and_target(tmp_path):
    run_js(tmp_path, '''
const claude = {sessionId:'claude', harness:'claude', alive:true, inTmux:'mixed:0.0'};
const codex = {sessionId:'codex', harness:'codex', alive:true, inTmux:'mixed:2.0'};
sessions.value = [claude, codex];
for (const session of [codex, {sessionId:'headless', harness:'codex', alive:true, headless:true},
  {sessionId:'history', harness:'codex', alive:false}]) {
  const row = looseRowForSession(session);
  jumpToClaudeSession(row);
  assert.equal(selectedSession.value, session);
  assert.equal(selectedSession.value.inTmux, session.inTmux);
  const split = chatSplitTarget(row);
  const url = new URL(chatSplitUrl(split, true), 'http://localhost');
  assert.equal(url.searchParams.get('harness'), 'codex');
  assert.equal(url.searchParams.get('session'), session.sessionId);
  assert.equal(url.searchParams.get('embed'), '1');
}
''', [fn('jumpToClaudeSession'), fn('chatSplitTarget'), fn('chatSplitUrl')])


def test_window_open_active_and_search_respect_harness(tmp_path):
    run_js(tmp_path, '''
const claude = {sessionId:'same-id', harness:'claude', alive:true};
const codex = {sessionId:'same-id', harness:'codex', alive:true, lastUserMessage:'Codex fix', _customName:'Migration'};
sessions.value = [claude, codex];
const t = {name:'mixed', windows:[{index:0,name:'chat',agent:{sessionId:'same-id',harness:'claude'}},
  {index:1,name:'chat',agent:{sessionId:'same-id',harness:'codex'}}]};
tmuxTree.value = [t];
selectedSession.value = claude;
assert.equal(isTmuxWindowActive(t,t.windows[1]), false);
await openTmuxWindow(t,t.windows[1]);
assert.deepEqual(selectedSession.value, { ...codex, _tmuxChatWindow: { session: 'mixed', index: 1 } });
assert.equal(isTmuxWindowActive(t,t.windows[0]), false);
tmuxTreeFilter.value = 'codex';
assert.equal(filteredTmuxTree.value.length, 1);
assert.equal(agentWindowRows.value.length, 1);
assert.equal(agentWindowRows.value[0].title, 'Migration');
assert.equal(agentWindowRows.value[0].preview, 'Codex fix');
''', [fn('openTmuxWindow'), fn('isTmuxWindowActive'), fn('tmuxWindowMatches'),
      computed('filteredTmuxTree'), computed('agentWindowRows')])


def test_refresh_all_agents_preserves_snapshot_on_failure_and_ignores_old_responses(tmp_path):
    run_js(tmp_path, '''
{load_fn}
let loadSessionsSeq = 0, selectionEpoch = 0;
const loadingSessions = ref(false), sharedViewMode = false, deepLinkSessionId = '', _LS_SESSIONS = 'sessions';
let deepLinkConsumed = true;
const _lsSet = () => {};
let pending = [];
global.fetch = url => new Promise(resolve => pending.push({url, resolve}));
const old = loadSessions();
const latest = loadSessions();
assert.equal(pending[1].url, '/api/agent/sessions?include_dead=true');
const snapshot = [{sessionId:'c', harness:'claude'}, {sessionId:'x',harness:'codex'}];
pending[1].resolve({ok:true, json:async () => snapshot});
await latest;
pending[0].resolve({ok:true, json:async () => []});
await old;
assert.deepEqual(sessions.value, snapshot);
assert.deepEqual(codexSessions.value, [snapshot[1]]);
console.error = () => {};
const failed = loadSessions();
pending[2].resolve({ok:false,status:503});
await failed;
assert.deepEqual(sessions.value, snapshot);
const empty = loadSessions();
pending[3].resolve({ok:true, json:async () => []});
await empty;
assert.deepEqual(sessions.value, []);
assert.deepEqual(codexSessions.value, []);
'''.replace('{load_fn}', fn('loadSessions')), [])


@pytest.mark.parametrize('mode', ['claude', 'codex', 'agy'])
def test_new_agent_window_launches_command_and_refreshes_discovery(tmp_path, mode):
    start = HTML.index('    const TMUX_NEWWIN_MODES = [')
    modes = HTML[start:HTML.index('\n    ];', start) + len('\n    ];')]
    run_js(tmp_path, f'''
{fn('confirmTmuxNewWindow')}
const mode = {json.dumps(mode)};
const tmuxNewWin = ref({{session:'mixed',name:'new',cwd:'/project',mode,command:'',busy:false}});
const tmuxExpanded = ref(new Set(['mixed']));
let body, opened, delayed, refreshes = 0;
const loadSessions = () => {{ refreshes++; }};
const loadTmuxTree = async () => {{ tmuxTree.value = [{{name:'mixed',windows:[{{index:7}}]}}]; }};
const openTmuxWindow = (t,w) => {{ opened = [t.name,w.index]; }};
const setTimeout = callback => {{ delayed = callback; }};
global.fetch = async (url, options) => {{ body = JSON.parse(options.body); return {{ok:true,json:async () => ({{success:true,index:7}})}}; }};
await confirmTmuxNewWindow();
assert.equal(body.command, mode);
assert.deepEqual(opened, ['mixed',7]);
assert.equal(tmuxNewWin.value, null);
delayed();
assert.equal(refreshes, 1);
''', [modes])


@pytest.mark.parametrize('harness', ['claude', 'codex', 'agy'])
def test_grouping_one_window_does_not_hide_its_sibling(tmp_path, harness):
    run_js(tmp_path, f'''
const h = {json.dumps(harness)};
const first = {{sessionId:'one', harness:h, alive:true, inTmux:'mixed:1.0'}};
const second = {{sessionId:'two', harness:h, alive:true, inTmux:'mixed:2.0'}};
sessions.value = [first, second];
const grouped = new Set(sessionGroupKeys(first));
assert.equal(sessionGroupKeys(second).some(key => grouped.has(key)), false);
assert.equal(grouped.has(`local:${{h}}:tmux:mixed:1`), true);
// A single-window legacy group still resolves after tmux identity gains a UUID.
sessions.value = [first];
assert.equal(sessionGroupKeys(first).includes(`local:${{h}}:tmux:mixed`), true);
''', [fn('sessionPinSource'), fn('sessionPinKey'), fn('sessionGroupKeys')])


@pytest.mark.parametrize('harness', ['claude', 'codex', 'agy'])
def test_chat_request_failure_keeps_retry_and_never_overrides_new_selection(tmp_path, harness):
    run_js(tmp_path, f'''
const harness = {json.dumps(harness)};
const t = {{name:'mixed'}}, w = {{index:1,name:'agent',agent:{{sessionId:'old',harness}}}};
let finish;
global.fetch = () => new Promise(resolve => {{finish = resolve;}});
const old = openTmuxWindow(t,w);
const newer = {{sessionId:'newer',harness:{json.dumps(harness)}}};
selectionEpoch++;
selectedSession.value = newer;
finish({{ok:false,status:404}});
await old;
assert.equal(selectedSession.value, newer);
assert.equal(selectedTmuxWindow.value, null);
selectedSession.value = null;
global.fetch = async () => ({{ok:false,status:403}});
await openTmuxWindow(t,w);
assert.equal(selectedTmuxWindow.value.session, 'mixed');
assert.equal(selectedTmuxWindow.value.autoChat, false);
assert.match(tmuxChatError.value, /访问权限/);
assert.equal(tmuxChatLoading.value, false);
''', [fn('openTmuxWindow')])


@pytest.mark.parametrize('harness', ['claude', 'codex', 'agy'])
@pytest.mark.parametrize('mode, expected_chat', [('auto', True), ('terminal', False)])
def test_discovery_promotes_starting_agent_but_keeps_explicit_terminal(tmp_path, harness, mode, expected_chat):
    run_js(tmp_path, f'''
{fn('loadTmuxTree')}
let loadTmuxTreeSeq = 0;
const tmuxTreeLoading = ref(false), tmuxTreeError = ref('');
const t = {{name:'mixed',windows:[{{index:2,name:'starting'}}]}};
await openTmuxWindow(t,t.windows[0],{json.dumps(mode)});
assert.equal(selectedTmuxWindow.value.session,'mixed');
const session = {{sessionId:'ready',harness:{json.dumps(harness)},alive:true,inTmux:'mixed:2.0'}};
sessions.value = [session];
t.windows[0].agent = {{sessionId:'ready',harness:session.harness}};
global.fetch = async () => ({{ok:true,json:async () => [t]}});
await loadTmuxTree();
assert.equal(!!selectedSession.value,{str(expected_chat).lower()});
assert.equal(!!selectedTmuxWindow.value,{str(not expected_chat).lower()});
''', [fn('openTmuxWindow')])


@pytest.mark.parametrize('harness', ['claude', 'codex', 'agy'])
def test_split_link_opens_chat_not_yet_in_list_snapshot(tmp_path, harness):
    run_js(tmp_path, f'''
{fn('loadSessions')}
let loadSessionsSeq = 0;
const loadingSessions = ref(false), sharedViewMode = false, deepLinkSessionId = 'requested';
const deepLinkHarness = {json.dumps(harness)}, _LS_SESSIONS = 'sessions';
let deepLinkConsumed = false;
const detail = {{sessionId:'requested',harness:deepLinkHarness,alive:true}};
const requested = [];
global.fetch = async url => {{ requested.push(url); return {{ok:true,json:async () => url.includes('include_dead') ? [] : detail}}; }};
await loadSessions();
assert.equal(requested.length,2);
assert.equal(selectedSession.value,detail);
assert.equal(deepLinkConsumed,true);
assert.equal(deepLinkError.value,'');
''')


def test_terminal_split_uses_app_wrapper_for_later_chat_discovery(tmp_path):
    run_js(tmp_path, '''
const target = {win:{session:'mixed window',index:3}};
const url = new URL(chatSplitUrl(target,true),'http://localhost');
assert.equal(url.pathname,'/');
assert.equal(url.searchParams.get('tmuxSession'),'mixed window');
assert.equal(url.searchParams.get('tmuxWindow'),'3');
assert.equal(url.searchParams.get('embed'),'1');
''', [fn('chatSplitUrl')])



def test_closing_or_changing_terminal_cancels_late_chat_open(tmp_path):
    run_js(tmp_path, '''
const t = {name:'mixed'}, w = {index:1,agent:{sessionId:'late',harness:'codex'}};
let finish;
global.fetch = () => new Promise(resolve => { finish = resolve; });
const old = openTmuxWindow(t,w);
await openTmuxWindow(t,{index:2,name:'shell'},'terminal');
finish({ok:true,json:async () => ({sessionId:'late',harness:'codex'})});
await old;
assert.equal(selectedSession.value,null);
assert.equal(selectedTmuxWindow.value.index,2);
const closed = openTmuxWindow(t,w);
closeTmuxWindow();
finish({ok:true,json:async () => ({sessionId:'late',harness:'codex'})});
await closed;
assert.equal(selectedSession.value,null);
assert.equal(selectedTmuxWindow.value,null);
assert.equal(tmuxChatLoading.value,false);
''', [fn('openTmuxWindow'),fn('closeTmuxWindow')])


def test_split_network_error_has_feedback_and_can_retry(tmp_path):
    run_js(tmp_path, f'''
{fn('loadSessions')}
let loadSessionsSeq = 0;
const loadingSessions = ref(false), sharedViewMode = false, deepLinkSessionId = 'requested';
const deepLinkHarness = 'codex', _LS_SESSIONS = 'sessions';
let deepLinkConsumed = false;
console.error = () => {{}};
global.fetch = async () => {{throw new Error('offline');}};
await loadSessions();
assert.match(deepLinkError.value,/连接/);
assert.equal(loadingSessions.value,false);
assert.equal(deepLinkConsumed,false);
const detail = {{sessionId:'requested',harness:'codex'}};
global.fetch = async url => ({{ok:true,json:async () => url.includes('include_dead') ? [] : detail}});
await loadSessions();
assert.equal(deepLinkError.value,'');
assert.equal(selectedSession.value,detail);
''')



def test_agy_sidebar_sharing_and_owner_use_the_native_uuid(tmp_path):
    run_js(tmp_path, """
const agent = {sessionId:'11111111-1111-4111-8111-111111111111', harness:'agy',
  ownerUserId:'user:alice', alive:true, inTmux:'agy-work:3', tmuxPaneId:'%17'};
const row = looseRowForSession(agent);
assert.equal(rowShareSession(row), agent);
assert.equal(sessionOwnerId(row), 'user:alice');
assert.equal(rowSessionSource(row).tmuxPaneId, '%17');
""", [fn('rowShareSession'), fn('sessionOwnerId')])
