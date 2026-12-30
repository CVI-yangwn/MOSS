"""Tests for Windows Snap-style multi-pane split tiling in index.html."""

from __future__ import annotations

import subprocess
from pathlib import Path

HTML = (Path(__file__).resolve().parents[1] / "moss" / "static" / "index.html").read_text(encoding="utf-8")


def _extract_fn(name: str) -> str:
    for prefix in (f"    function {name}(", f"    async function {name}("):
        idx = HTML.find(prefix)
        if idx != -1:
            end = HTML.index("\n    }", idx) + len("\n    }")
            return HTML[idx:end]
    raise AssertionError(f"Function {name} not found in index.html")


def _extract_const_array(name: str) -> str:
    prefix = f"    const {name} = ["
    idx = HTML.index(prefix)
    end = HTML.index("\n    ];", idx) + len("\n    ];")
    return HTML[idx:end]


def _run_node(tmp_path: Path, body: str) -> None:
    helpers = [
        "const MAX_SPLIT_PANES = 4;",
        _extract_fn("cloneSplitTree"),
        _extract_fn("splitTreePaneIds"),
        _extract_fn("_collectSameDirChain"),
        _extract_fn("_rebuildBalancedChain"),
        _extract_fn("rebalanceSplitTree"),
        _extract_fn("computeSplitLayout"),
        _extract_fn("splitTreeReplaceLeaf"),
        _extract_fn("splitTreeRemoveLeaf"),
        _extract_fn("splitTreeRemove"),
        _extract_fn("splitTreeSwapLeaves"),
        _extract_fn("splitTreeInsert"),
        _extract_fn("splitTreeMove"),
        _extract_fn("splitTreeSetRatio"),
        _extract_const_array("SNAP_LAYOUT_PRESETS"),
        _extract_fn("formatRectRatio"),
        _extract_fn("detectSnapTarget"),
    ]
    script = (
        "const assert = require('node:assert/strict');\n"
        + "\n".join(helpers)
        + "\n"
        + body
        + "\nconsole.log('SPLIT_TILING_OK');\n"
    )
    path = tmp_path / "split_tiling.cjs"
    path.write_text(script, encoding="utf-8")
    res = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    assert "SPLIT_TILING_OK" in res.stdout


def test_split_tree_auto_equalizes_2_3_4_panes_and_restores_on_remove(tmp_path: Path):
    _run_node(
        tmp_path,
        r"""
const approx = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) < eps, `${a} != ${b}`);

// 1 pane
let tree = { type: 'leaf', paneId: 'main' };
let layout = computeSplitLayout(tree);
assert.deepEqual(layout.order, ['main']);
assert.equal(layout.dividers.length, 0);
approx(layout.rects.main.w, 1);
approx(layout.rects.main.h, 1);

// Split right -> 50% | 50%
tree = splitTreeInsert(tree, 'main', 'p1', 'right');
layout = computeSplitLayout(tree);
assert.deepEqual(layout.order, ['main', 'p1']);
assert.equal(layout.dividers.length, 1);
assert.equal(layout.dividers[0].dir, 'row');
approx(layout.rects.main.w, 0.5);
approx(layout.rects.p1.w, 0.5);
approx(layout.rects.p1.x, 0.5);

// Split right of p1 -> auto-distributes into 3 equal columns (33.33% each!)
tree = splitTreeInsert(tree, 'p1', 'p2', 'right');
layout = computeSplitLayout(tree);
assert.deepEqual(layout.order, ['main', 'p1', 'p2']);
assert.equal(layout.dividers.length, 2);
approx(layout.rects.main.w, 1 / 3);
approx(layout.rects.p1.w, 1 / 3);
approx(layout.rects.p2.w, 1 / 3);
approx(layout.rects.p1.x, 1 / 3);
approx(layout.rects.p2.x, 2 / 3);

// Close p2 -> automatically re-balances back to 50% | 50%
tree = splitTreeRemove(tree, 'p2');
layout = computeSplitLayout(tree);
assert.deepEqual(layout.order, ['main', 'p1']);
approx(layout.rects.main.w, 0.5);
approx(layout.rects.p1.w, 0.5);

// Split bottom of p1 -> 1 left (50% x 100%) + 2 right (50% x 50% each)
tree = splitTreeInsert(tree, 'p1', 'p2', 'bottom');
layout = computeSplitLayout(tree);
assert.deepEqual(layout.order, ['main', 'p1', 'p2']);
approx(layout.rects.main.w, 0.5);
approx(layout.rects.main.h, 1);
approx(layout.rects.p1.w, 0.5);
approx(layout.rects.p1.h, 0.5);
approx(layout.rects.p2.y, 0.5);
approx(layout.rects.p2.h, 0.5);

// Split bottom of main -> 2x2 four-pane grid
tree = splitTreeInsert(tree, 'main', 'p3', 'bottom');
layout = computeSplitLayout(tree);
assert.deepEqual(layout.order, ['main', 'p3', 'p1', 'p2']);
for (const pid of layout.order) {
  approx(layout.rects[pid].w, 0.5);
  approx(layout.rects[pid].h, 0.5);
}
""",
    )


def test_split_tree_swap_move_and_ratio_clamping(tmp_path: Path):
    _run_node(
        tmp_path,
        r"""
const approx = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) < eps, `${a} != ${b}`);

let tree = splitTreeInsert({ type: 'leaf', paneId: 'main' }, 'main', 'p1', 'right');
const divId = computeSplitLayout(tree).dividers[0].id;
tree = splitTreeSetRatio(tree, divId, 0.35);
approx(computeSplitLayout(tree).rects.main.w, 0.35);

// Clamps extreme ratios safely
tree = splitTreeSetRatio(tree, divId, 0.02);
approx(computeSplitLayout(tree).rects.main.w, 0.18);
tree = splitTreeSetRatio(tree, divId, 0.99);
approx(computeSplitLayout(tree).rects.main.w, 0.82);

// Swapping preserves custom ratio while exchanging pane positions
tree = splitTreeSetRatio(tree, divId, 0.4);
tree = splitTreeMove(tree, 'p1', 'main', 'center');
let layout = computeSplitLayout(tree);
assert.deepEqual(layout.order, ['p1', 'main']);
approx(layout.rects.p1.w, 0.4);
approx(layout.rects.main.w, 0.6);

// Moving p1 to bottom of main converts 2-col into equal 2-row
tree = splitTreeMove(tree, 'p1', 'main', 'bottom');
layout = computeSplitLayout(tree);
assert.deepEqual(layout.order, ['main', 'p1']);
approx(layout.rects.main.w, 1);
approx(layout.rects.main.h, 0.5);
approx(layout.rects.p1.y, 0.5);
approx(layout.rects.p1.h, 0.5);
""",
    )


def test_detect_snap_target_matches_exact_windows_snap_zones_and_limits(tmp_path: Path):
    _run_node(
        tmp_path,
        r"""
const approx = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) < eps, `${a} != ${b}`);

const single = { type: 'leaf', paneId: 'main' };

// Empty workspace: always full-pane "在这里打开"
const emptyHit = detectSnapTarget(0.92, 0.5, single, { hasMainContent: false });
assert.equal(emptyHit.zone, 'center');
assert.equal(emptyHit.label, '在这里打开');

// Single pane with content: left/right/top/bottom/center
const rightHit = detectSnapTarget(0.92, 0.5, single, { hasMainContent: true });
assert.equal(rightHit.zone, 'right');
approx(rightHit.rect.x, 0.5);
approx(rightHit.rect.w, 0.5);
assert.equal(rightHit.ratioText, '50% 宽');

const topHit = detectSnapTarget(0.5, 0.08, single, { hasMainContent: true });
assert.equal(topHit.zone, 'top');
approx(topHit.rect.y, 0);
approx(topHit.rect.h, 0.5);
assert.equal(topHit.ratioText, '50% 高');

const centerHit = detectSnapTarget(0.5, 0.5, single, { hasMainContent: true });
assert.equal(centerHit.zone, 'center');

// 2-column layout: dragging near right edge of right pane previews exact 33% 3-col width
const twoCol = splitTreeInsert(single, 'main', 'p1', 'right');
const thirdColHit = detectSnapTarget(0.92, 0.5, twoCol, { stageW: 1200, stageH: 800, canAddPane: true });
assert.equal(thirdColHit.zone, 'right');
approx(thirdColHit.rect.w, 1 / 3);
assert.equal(thirdColHit.ratioText, '33% 宽');

// Outer bottom edge on 2-col previews full-width bottom split (root-bottom)
const rootBottom = detectSnapTarget(0.5, 0.99, twoCol, { stageW: 1200, stageH: 800, canAddPane: true });
assert.equal(rootBottom.zone, 'root-bottom');
approx(rootBottom.rect.w, 1);
approx(rootBottom.rect.h, 0.5);

// Dragging existing pane over itself is a noop
const selfHit = detectSnapTarget(0.75, 0.5, twoCol, { draggingPaneId: 'p1' });
assert.equal(selfHit.kind, 'noop');

// Dragging existing pane over another pane's center swaps
const swapHit = detectSnapTarget(0.25, 0.5, twoCol, { draggingPaneId: 'p1' });
assert.equal(swapHit.zone, 'center');
assert.equal(swapHit.label, '与该窗口对调');

// At MAX_SPLIT_PANES limit, sidebar drag gracefully falls back to replace
const capHit = detectSnapTarget(0.92, 0.5, twoCol, { canAddPane: false });
assert.equal(capHit.zone, 'center');
assert.match(capHit.label, /上限/);

// Hovering over an empty placeholder pane snaps directly into it
const emptySlotHit = detectSnapTarget(0.92, 0.5, twoCol, { emptyPaneIds: ['p1'], canAddPane: false });
assert.equal(emptySlotHit.zone, 'center');
assert.equal(emptySlotHit.targetPaneId, 'p1');
assert.equal(emptySlotHit.label, '放入此分屏');
""",
    )


def test_snap_layout_presets_tile_unit_square_without_overlap(tmp_path: Path):
    _run_node(
        tmp_path,
        r"""
const approx = (a, b, eps = 1e-6) => assert.ok(Math.abs(a - b) < eps, `${a} != ${b}`);
assert.equal(SNAP_LAYOUT_PRESETS.length, 5);

for (const preset of SNAP_LAYOUT_PRESETS) {
  const ids = preset.slots.map((_, i) => (i === 0 ? 'main' : `p${i}`));
  const tree = preset.buildTree(ids);
  const layout = computeSplitLayout(tree);
  assert.deepEqual(layout.order, ids, preset.id);
  let totalArea = 0;
  for (let i = 0; i < ids.length; i++) {
    const r = layout.rects[ids[i]];
    const s = preset.slots[i];
    approx(r.x, s.x);
    approx(r.y, s.y);
    approx(r.w, s.w);
    approx(r.h, s.h);
    totalArea += r.w * r.h;
  }
  approx(totalArea, 1.0);
}
""",
    )


def test_multi_pane_alert_suppression_ignores_empty_slots(tmp_path: Path):
    displayed_fn = _extract_fn("displayedAlertSessions")
    script = (
        "const assert = require('node:assert/strict');\n"
        "const ref = v => ({ value: v });\n"
        "const selectedSession = ref({ sessionId: 'main-1', harness: 'codex' });\n"
        "const selectedTmuxWindow = ref(null);\n"
        "const selectedTmuxSession = ref(null);\n"
        "const mainTab = ref('chat');\n"
        "const pdfReader = { active: false };\n"
        "const subagentView = ref(null);\n"
        "const isNarrowScreen = ref(false);\n"
        "const orchOpen = ref(false);\n"
        "const embedMode = false, sharedViewMode = false;\n"
        "const document = { hidden: false };\n"
        "const chatSplit = ref(null);\n"
        "const splitPanes = ref([\n"
        "  { id: 'p1', empty: false, sid: 's-claude', harness: 'claude' },\n"
        "  { id: 'p2', empty: true, sid: '', harness: '' },\n"
        "  { id: 'p3', empty: false, sid: 's-agy', harness: 'agy' },\n"
        "]);\n"
        + displayed_fn
        + "\n"
        "const visible = displayedAlertSessions();\n"
        "assert.deepEqual(visible.map(x => `${x.harness}:${x.sessionId}`), ['codex:main-1', 'claude:s-claude', 'agy:s-agy']);\n"
        "isNarrowScreen.value = true;\n"
        "assert.deepEqual(displayedAlertSessions().map(x => x.sessionId), ['main-1']);\n"
        "console.log('MULTI_ALERT_OK');\n"
    )
    path = tmp_path / "multi_alert.cjs"
    path.write_text(script, encoding="utf-8")
    res = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    assert "MULTI_ALERT_OK" in res.stdout


def test_legacy_split_storage_migrates_cleanly(tmp_path: Path):
    helpers = [
        "const MAX_SPLIT_PANES = 4;",
        "const _LS_CHAT_SPLIT = 'moss_chat_split';",
        "const _LS_SPLIT_LAYOUT = 'moss_split_layout_v2';",
        "const embedMode = false, sharedViewMode = false;",
        "const window = { innerWidth: 1440 };",
        "const store = { moss_chat_split: { sid: 'sess-1', harness: 'claude', title: 'Session One', width: 580 } };",
        "const _lsGet = k => store[k] || null;",
        _extract_fn("cloneSplitTree"),
        _extract_fn("splitTreePaneIds"),
        _extract_fn("normalizeChatSplit"),
        _extract_fn("loadInitialSplitState"),
        _extract_fn("computeSplitLayout"),
    ]
    body = r"""
const migrated = loadInitialSplitState();
assert.equal(migrated.panes.length, 1);
assert.equal(migrated.panes[0].id, 'p1');
assert.equal(migrated.panes[0].sid, 'sess-1');
const layout = computeSplitLayout(migrated.tree);
assert.deepEqual(layout.order, ['main', 'p1']);
assert.ok(layout.rects.main.w > 0.25 && layout.rects.main.w < 0.75);
console.log('MIGRATE_OK');
"""
    path = tmp_path / "migrate.cjs"
    path.write_text("const assert = require('node:assert/strict');\n" + "\n".join(helpers) + "\n" + body, encoding="utf-8")
    res = subprocess.run(["node", str(path)], capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    assert "MIGRATE_OK" in res.stdout


def test_index_html_split_tiling_markup_and_legacy_compat():
    assert 'class="workspace-stage"' in HTML
    assert 'class="workspace-snap-overlay"' in HTML
    assert 'class="snap-layouts-dock"' in HTML
    assert 'class="snap-ghost"' in HTML
    assert 'class="split-divider"' in HTML
    assert 'class="split-layout-popover"' in HTML
    assert 'ref="chatSplitFrame"' in HTML
    assert "moss_split_layout_v2" in HTML
    assert "moss_chat_split" in HTML
    # Layout button in main-header hides when tiled so it is not duplicated with main-split-head.
    assert 'v-if="!sharedViewMode && !embedMode && !isNarrowScreen && !hasChatSplits" class="split-layout-btn' in HTML
    assert "已暂停自动滚到底部" in HTML
    # Vue 3 ignores :class bindings on the mount root #app, so embedMode must apply the class imperatively.
    assert "document.getElementById('app')?.classList.add('embed-mode')" in HTML
    workspace_css = (Path(__file__).resolve().parents[1] / "moss" / "static" / "workspace.css").read_text(encoding="utf-8")
    assert ":is(#app.embed-mode, .main.is-tiled) .main-header" in workspace_css
    assert "#app .main.canvas-open > :not(.main-header, .main-split-head, #canvas-host)" in workspace_css
