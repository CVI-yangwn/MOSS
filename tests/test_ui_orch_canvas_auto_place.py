"""Regression test: selecting or creating a live window must not auto-place a brick on the orchestrator canvas."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest


HTML = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node is required")


def _extract_fn(name: str) -> str:
    match = re.search(r"^    (?:async )?function " + re.escape(name) + r"\(", HTML, re.M)
    assert match, f"missing function {name}"
    start = match.start()
    end = HTML.index("\n    }\n", start) + len("\n    }")
    return HTML[start:end]


def _run_load_orchestrator_data(tmp_path: Path, loops_json: str) -> dict:
    script = f"""
const ref = v => ({{ value: v }});
const selectedSession = ref({{ sessionId: 'new-win-1', harness: 'codex', alive: true }});
const orchLoading = ref(false);
const orchAllLoops = ref([]);
const orchLoops = ref([]);
const orchDelegations = ref([]);
const orchRooms = ref([]);
const orchLoopInstructions = {{}};
const orchLoopCwd = {{}};
const orchRoomAddRole = {{}};
const orchCanvasNodes = {{}};
let canvasLoadSequence = 0;
const orchAllLiveCandidates = ref([
  {{ key: 'codex:new-win-1', sessionId: 'new-win-1', harness: 'codex', tmuxSession: 'win1', displayName: 'win1', title: 'win1', cwd: '/repo', cwdShort: 'repo' }},
]);
const localAgentSessionId = s => s?.sessionId || '';
const _saveCanvasNodes = () => {{}};
const _syncLoopsToLinkBricks = () => {{}};
const fetch = async (url) => ({{
  json: async () => {{
    if (url === '/api/orchestrator/loops') return {{ success: true, loops: {loops_json} }};
    if (url.startsWith('/api/orchestrator/delegations')) return {{ success: true, delegations: [] }};
    if (url === '/api/collab/rooms') return {{ success: true, rooms: [] }};
    return {{}};
  }},
}});

{_extract_fn('_ensureNodePlaced')}
{_extract_fn('loadOrchestratorData')}

(async () => {{
  await loadOrchestratorData();
  console.log(JSON.stringify(Object.keys(orchCanvasNodes).sort()));
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
    js_path = tmp_path / "check_orch_canvas.cjs"
    js_path.write_text(script, encoding="utf-8")
    proc = subprocess.run(["node", str(js_path)], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    import json
    return json.loads(proc.stdout.strip())


def test_selecting_new_live_window_does_not_auto_place_canvas_brick(tmp_path):
    placed = _run_load_orchestrator_data(tmp_path, "[]")
    assert placed == [], f"new/selected live window should not auto-appear on canvas, got: {placed}"


def test_active_loop_endpoints_still_appear_without_placing_unrelated_selected_window(tmp_path):
    loops = (
        '[{"id":"lp1","cwd":"/repo","instructions":"review",'
        '"builder":{"harness":"claude","sessionId":"b1","tmuxSession":"tb"},'
        '"reviewer":{"harness":"codex","sessionId":"r1","tmuxSession":"tr"}}]'
    )
    placed = _run_load_orchestrator_data(tmp_path, loops)
    assert placed == ["claude:b1", "codex:r1"]
