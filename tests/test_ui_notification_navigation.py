"""Exercise shipped notification routing without a personal-list dependency."""

import json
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
    line_end = HTML.index('\n', start)
    if HTML[start:line_end].endswith('}'):
        return HTML[start:line_end]
    return HTML[start:HTML.index('\n    }\n', start) + len('\n    }')]


BASE = '''
const assert = require('node:assert/strict');
const ref = value => ({value});
const sessions = ref([]), codexSessions = ref([]), groupMemberSessions = ref([]), tmuxTree = ref([]);
const tmuxExpanded = ref(new Set()), selectedSession = ref(null), showSidebar = ref(true);
let selectionEpoch = 0, openTmuxWindowSeq = 0, notificationJumpSeq = 0, sharedViewMode = false;
const selected = [], toasts = [], reads = [], closed = [];
const selectSession = async session => { selectionEpoch++; selectedSession.value = session; selected.push(session); };
const toggleTmuxExpanded = name => tmuxExpanded.value.add(name);
const showToast = message => toasts.push(message);
const updateAttention = async (item, changes) => reads.push([item,changes]);
const alertPopClose = id => closed.push(id);
const pinToBottom = () => {};
const window = {focus() {}};
const storage = new Map();
const localStorage = {setItem: (key,value) => storage.set(key,value)};
let fetch = async () => { throw new Error('Unexpected fetch'); };
'''


def run_js(tmp_path, script):
    helpers = ['sessionKind', 'sessionNodeId', 'canonicalUiHarness', 'notificationTarget',
               'notificationMatches', 'notificationWindow', 'jumpToNotifSession',
               'alertPopOpen', 'attentionSession', 'openAttentionSession']
    path = tmp_path / 'notifications.cjs'
    path.write_text(BASE + '\n' + '\n'.join(fn(name) for name in helpers)
                    + '\n(async () => {\n' + script + '\n})().catch(e => { console.error(e); process.exit(1); });')
    result = subprocess.run(['node', str(path)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('harness', ['claude', 'codex', 'agy', 'hermes'])
def test_unlisted_notification_opens_exact_detail_and_window(tmp_path, harness):
    run_js(tmp_path, f'''
const harness = {json.dumps(harness)};
const session = {{sessionId:'wanted',harness,tmuxSession:'mixed:2'}};
tmuxTree.value = [{{name:'mixed',windows:[
  {{index:1,agent:{{sessionId:'sibling',harness}}}},
  {{index:2,agent:{{sessionId:'wanted',harness}}}}
]}}];
fetch = async url => {{
  assert.equal(url, `/api/agent/sessions/wanted?harness=${{harness}}`);
  return {{ok:true,json:async()=>session}};
}};
assert.equal(await jumpToNotifSession({{sessionKey:`local:${{harness}}:wanted`,sessionId:'wanted'}}),true);
assert.deepEqual(selected,[session]);
assert.equal(showSidebar.value,false);
assert.ok(tmuxExpanded.value.has('mixed'));
assert.deepEqual(sessions.value,[]);
''')


def test_notification_target_preserves_full_identity(tmp_path):
    run_js(tmp_path, '''
const notification = {sessionKey:'local:codex:tmux:mixed:2', sessionId:'tmux:mixed:2',
  harness:'codex',tmuxSession:'mixed:2',fleetNodeId:'local',cwdShort:'project',summary:'done'};
const target = notificationTarget(notification);
assert.equal(target.sessionKey, notification.sessionKey);
assert.equal(target.harness,'codex');
assert.equal(target.tmuxSession,'mixed:2');
assert.equal(target.localSessionId,'tmux:mixed:2');
assert.equal(target.sessionId,'tmux:mixed:2');
''')


def test_legacy_id_only_notification_loads_detail_without_guessing_harness(tmp_path):
    run_js(tmp_path, '''
fetch = async url => {
  assert.equal(url,'/api/agent/sessions/old-uuid?harness=');
  return {ok:true,json:async()=>({sessionId:'old-uuid',harness:'codex',alive:false})};
};
assert.equal(await jumpToNotifSession({sessionId:'old-uuid'}),true);
assert.equal(selected[0].harness,'codex');
''')


def test_tmux_placeholder_uses_exact_window_and_harness(tmp_path):
    run_js(tmp_path, '''
tmuxTree.value = [{name:'mixed',windows:[
  {index:1,active:true,agent:{sessionId:'claude-id',harness:'claude'}},
  {index:2,agent:{sessionId:'codex-id',harness:'codex'}}
]}];
fetch = async url => {
  assert.equal(url,'/api/agent/sessions/codex-id?harness=codex');
  return {ok:true,json:async()=>({sessionId:'codex-id',harness:'codex'})};
};
assert.equal(await jumpToNotifSession({sessionKey:'local:codex:tmux:mixed:2'}),true);
assert.equal(selected[0].sessionId,'codex-id');
assert.equal(notificationWindow(notificationTarget({sessionId:'tmux:mixed'})),null);
''')


def test_cached_same_id_from_another_harness_cannot_capture_jump(tmp_path):
    run_js(tmp_path, '''
sessions.value = [{sessionId:'tmux:worker',harness:'claude'}];
fetch = async url => {
  assert.equal(url,'/api/agent/sessions/tmux%3Aworker?harness=codex');
  return {ok:true,json:async()=>({sessionId:'tmux:worker',harness:'codex'})};
};
assert.equal(await jumpToNotifSession({sessionKey:'local:codex:tmux:worker'}),true);
assert.equal(selected[0].harness,'codex');
assert.equal(sessions.value[0].harness,'claude');
''')


@pytest.mark.parametrize('status', [403,404,500])
def test_failed_popup_stays_visible_and_can_retry(tmp_path, status):
    run_js(tmp_path, f'''
const popup = {{id:'popup',sessionKey:'local:codex:target',harness:'codex'}};
fetch = async()=>({{ok:false,status:{status}}});
await alertPopOpen(popup);
assert.deepEqual(closed,[]);
assert.deepEqual(selected,[]);
assert.ok(popup._jumpError);
assert.equal(popup._jumping,false);
fetch = async()=>({{ok:true,json:async()=>({{sessionId:'target',harness:'codex'}})}});
await alertPopOpen(popup);
assert.deepEqual(closed,['popup']);
assert.equal(popup._jumpError,'');
''')


def test_watchdog_reads_only_after_success_and_ignores_list_visibility(tmp_path):
    run_js(tmp_path, '''
const item = {session_id:'codex-target',payload:{harness:'codex'}};
assert.ok(attentionSession(item));
fetch = async()=>({ok:false,status:403});
await openAttentionSession(item);
assert.deepEqual(reads,[]);
fetch = async url=> {
  assert.equal(url,'/api/agent/sessions/codex-target?harness=codex');
  return {ok:true,json:async()=>({sessionId:'codex-target',harness:'codex'})};
};
await openAttentionSession(item);
assert.deepEqual(reads,[[item,{read:true}]]);
''')


@pytest.mark.parametrize('switch', ['notification','session','window'])
def test_delayed_jump_cannot_override_newer_navigation(tmp_path, switch):
    run_js(tmp_path, f'''
let resolve;
fetch = ()=> new Promise(r=>{{resolve=r;}});
const item = {{sessionId:'old',harness:'codex'}};
const pending = jumpToNotifSession(item);
if ({json.dumps(switch)} === 'notification') {{
  sessions.value = [{{sessionId:'new',harness:'claude'}}];
  await jumpToNotifSession({{sessionId:'new',harness:'claude'}});
}} else if ({json.dumps(switch)} === 'session') {{
  await selectSession({{sessionId:'new',harness:'claude'}});
}} else openTmuxWindowSeq++;
resolve({{ok:true,json:async()=>({{sessionId:'old',harness:'codex'}})}});
assert.equal(await pending,false);
assert.ok(selected.every(s=>s.sessionId==='new'));
assert.equal(item._jumping,false);
''')


def test_wrong_response_and_unidentified_notification_do_not_open_another_chat(tmp_path):
    run_js(tmp_path, '''
fetch = async()=>({ok:true,json:async()=>({sessionId:'wrong',harness:'codex'})});
const item = {sessionId:'wanted',harness:'codex'};
assert.equal(await jumpToNotifSession(item),false);
assert.ok(item._jumpError);
const missing = {cwdShort:'same-project',summary:'old notification'};
assert.equal(await jumpToNotifSession(missing),false);
assert.ok(missing._jumpError);
assert.deepEqual(selected,[]);
''')


def test_continued_claude_notification_opens_successor(tmp_path):
    run_js(tmp_path, '''
fetch = async()=>({ok:true,json:async()=>({sessionId:'next',continuedFrom:'old',harness:'claude'})});
assert.equal(await jumpToNotifSession({sessionId:'old',harness:'claude'}),true);
assert.equal(selected[0].sessionId,'next');
''')
