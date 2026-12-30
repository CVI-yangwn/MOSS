"""The message box belongs to the conversation it was typed in.

Runs the real draft block from static/index.html under node with minimal stubs.
"""

import json
import subprocess
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "moss" / "static" / "index.html").read_text(encoding="utf-8")
START = "    // ── Per-conversation composer drafts"
END = "    window.addEventListener('beforeunload'"


def _draft_block() -> str:
    start = HTML.index(START)
    end = HTML.index("\n", HTML.index(END, start))
    return HTML[start:end]


PRELUDE = r'''
const assert = require('node:assert/strict');
const ref = value => ({ value });
const store = new Map();
const _lsGet = key => { try { return JSON.parse(store.get(key)); } catch { return null; } };
const _lsSet = (key, val) => store.set(key, JSON.stringify(val));
const selectedSession = ref(null), inputMessage = ref(''), composerSegments = ref([]), attachedImages = ref([]);
const lastComposerFocus = ref('main'), inputArea = ref(null);
let _segSeq = 0; const _caretAtBlur = { id: 'main', pos: null };
let historyResets = 0; const resetComposerHistory = () => { historyResets++; };
const nextTick = fn => fn();
const sessionKey = s => s ? `local:${s.harness}:${s.sessionId}` : '';
const watchers = []; const watch = (src, cb) => watchers.push({ src, cb });
const window = { addEventListener() {} };
let lastKey = '';
// What Vue does: re-evaluate the source and call back when it changed.
function select(s) {
  selectedSession.value = s;
  const key = watchers[0].src();
  if (key !== lastKey) { lastKey = key; watchers[0].cb(key); }
}
function edited() { watchers[1].cb(); }
'''

def run_js(script: str) -> None:
    source = PRELUDE + "\n" + _draft_block() + "\n(async () => {\n" + script + "\n})().catch(e => { console.error(e); process.exit(1); });"
    result = subprocess.run(["node", "-e", source], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


A = "{ sessionId: 'a', harness: 'claude', alive: true, inTmux: 'proj:1.0' }"
B = "{ sessionId: 'b', harness: 'codex', alive: true, inTmux: 'proj:2.0' }"


def test_switching_conversation_swaps_the_box_instead_of_dragging_the_text_along():
    run_js(f'''
const A = {A}, B = {B};
select(A);
inputMessage.value = 'draft for A'; edited();
select(B);
assert.equal(inputMessage.value, '', 'B must not inherit what was typed for A');
inputMessage.value = 'draft for B'; edited();
select(A);
assert.equal(inputMessage.value, 'draft for A');
select(B);
assert.equal(inputMessage.value, 'draft for B');
''')


def test_quotes_and_attachments_stay_with_their_conversation():
    run_js(f'''
const A = {A}, B = {B};
select(A);
composerSegments.value = [{{ type: 'quote', id: 7, uuid: 'm1', label: '我', text: 'quoted' }}, {{ type: 'text', id: 8, text: 'see above' }}];
attachedImages.value = [{{ path: '/tmp/x.png', previewUrl: 'blob:x' }}];
inputMessage.value = 'main'; edited();
select(B);
assert.deepEqual(composerSegments.value, []); assert.deepEqual(attachedImages.value, []);
select(A);
assert.equal(composerSegments.value.length, 2); assert.equal(composerSegments.value[0].uuid, 'm1');
assert.equal(attachedImages.value[0].path, '/tmp/x.png');
assert.equal(inputMessage.value, 'main');
''')


def test_sending_or_clearing_forgets_the_draft():
    run_js(f'''
const A = {A}, B = {B};
select(A);
inputMessage.value = 'hello'; edited();
inputMessage.value = ''; edited();         // what sendMessage does after sending
select(B); select(A);
assert.equal(inputMessage.value, '');
assert.equal(composerDrafts.has('tmux:proj:1.0'), false);
''')


def test_a_session_id_that_rotates_inside_the_same_window_keeps_its_draft():
    run_js('''
select({ sessionId: 'old', harness: 'claude', alive: true, inTmux: 'proj:1.0' });
inputMessage.value = 'half written'; edited();
select({ sessionId: 'new-after-clear', harness: 'claude', alive: true, inTmux: 'proj:1.0' });
assert.equal(inputMessage.value, 'half written');
''')


def test_a_dead_session_is_keyed_by_session_not_by_its_stale_tmux_target():
    run_js('''
select({ sessionId: 'dead1', harness: 'claude', alive: false, inTmux: 'proj:1.0' });
inputMessage.value = 'for dead1'; edited();
select({ sessionId: 'dead2', harness: 'claude', alive: false, inTmux: 'proj:1.0' });
assert.equal(inputMessage.value, '');
select({ sessionId: 'dead1', harness: 'claude', alive: false, inTmux: 'proj:1.0' });
assert.equal(inputMessage.value, 'for dead1');
''')


def test_drafts_survive_a_page_reload_for_text_and_quotes_but_not_attachments():
    run_js(f'''
const A = {A};
select(A);
composerSegments.value = [{{ type: 'quote', id: 41, uuid: 'm9', label: 'x', text: 'q' }}];
attachedImages.value = [{{ path: '/tmp/x.png' }}];
inputMessage.value = 'unsent'; edited();
select(null);                               // forces a persist
const saved = JSON.parse(store.get('moss_composer_drafts_v1'));
assert.deepEqual(Object.keys(saved), ['tmux:proj:1.0']);
assert.equal(saved['tmux:proj:1.0'].text, 'unsent');
assert.equal(saved['tmux:proj:1.0'].images, undefined);
// "reload": a fresh page reads the persisted map
composerDrafts.clear();
for (const [k, v] of Object.entries(saved)) composerDrafts.set(k, v);
select(A);
assert.equal(inputMessage.value, 'unsent');
assert.equal(composerSegments.value[0].uuid, 'm9');
assert.ok(_segSeq >= 41, 'new quotes must not reuse a restored id');
''')


def test_only_the_most_recent_drafts_are_persisted():
    run_js('''
for (let i = 0; i < 70; i++) {
  select({ sessionId: 's' + i, harness: 'claude', alive: true, inTmux: 'p:' + i + '.0' });
  inputMessage.value = 'draft ' + i; edited();
}
select(null);
const saved = JSON.parse(store.get('moss_composer_drafts_v1'));
assert.equal(Object.keys(saved).length, 50);
assert.ok('tmux:p:69.0' in saved && !('tmux:p:0.0' in saved));
''')


def test_the_page_registers_the_watchers_and_no_longer_wipes_quotes_on_switch():
    assert "watch(() => composerDraftKey(selectedSession.value), switchComposerDraft);" in HTML
    old = "watch(() => sessionKey(selectedSession.value), () => { composerSegments.value = [];"
    assert old not in HTML  # quotes are now parked per conversation, not dropped
