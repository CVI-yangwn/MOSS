"""History de-duplication and ordering in the chat pane.

The reported symptom was MOSS "spontaneously sending 继续" in a pi session:
a user turn from 19:24 rendered *below* assistant output from 19:40. Nothing sent
it — finish_guard could not match the pane and codex_recovery only touches codex.
The transcript was mis-rendered by the merge layer:

  * de-duplication compared *text* over a short peephole (4 messages in
    normalizeHistoryMessages, 12 in mergeHistoryTail), so a legitimate repeat of
    a short message like "继续" was dropped as a duplicate, and
  * mergeHistoryTail only ever appended, so when a later poll re-delivered that
    message (poll pages are a 50-message sliding tail) it landed at the end.

These run the shipped functions under node so the assertions are about behaviour,
not about the source text.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HTML_PATH = Path(__file__).parents[1] / "moss" / "static" / "index.html"
HTML = HTML_PATH.read_text()

# Order matters only for readability; each is sliced out independently.
_EXPORTED = (
    "messagePlainText",
    "isSameUserText",
    "imagePromptText",
    "isSameLocalEcho",
    "hasServerIdentity",
    "messageTimeValue",
    "stableSortByTimestamp",
    "messageMergeKey",
    "normalizeHistoryMessages",
    "findLocalUserEchoIndex",
    "mergeHistoryTail",
)


def _fn_source(name: str) -> str:
    """Text of a top-level `function name(` declaration, up to the next one."""
    marker = f"    function {name}("
    assert marker in HTML, f"{name} is no longer a top-level function in index.html"
    body = HTML.split(marker, 1)[1]
    return marker + body.split("\n    function ", 1)[0]


def _module_source() -> str:
    # seenUuids is module-scope state in index.html; the extracted functions only
    # write to it, so a bare Set is a faithful stand-in.
    parts = ["const seenUuids = new Set();"]
    parts.extend(_fn_source(name) for name in _EXPORTED)
    parts.append("module.exports = {" + ", ".join(_EXPORTED) + "};")
    return "\n\n".join(parts)


def _run_js(tmp_path: Path, script: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available")
    module = tmp_path / "history_merge.cjs"
    module.write_text(_module_source())
    runner = tmp_path / "run.cjs"  # explicit CommonJS: newer node treats .js as ESM
    runner.write_text(
        f"const H = require({json.dumps(str(module))});\n"
        f"{script}\n"
    )
    proc = subprocess.run(
        [node, str(runner)], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}"
    return json.loads(proc.stdout)


# Ground truth from the ohc-pi rollout: two "继续" turns ~2 minutes apart, each
# with its own uuid, separated by assistant work.
_U1 = {"role": "user", "uuid": "3cbc0364", "content": "继续", "timestamp": 1788175377306}
_U2 = {"role": "user", "uuid": "1c2a88c1", "content": "继续", "timestamp": 1788175495306}


def _assistant(n: int) -> dict:
    """Assistant work `n` seconds after the first 继续.

    _U2 lands at +118s, so a caller places work before or after it via `n`.
    """
    return {
        "role": "assistant",
        "uuid": f"a{n}",
        "content": f"work {n}",
        "timestamp": 1788175377306 + n * 1000,
    }


def test_repeated_user_text_with_distinct_uuids_is_kept(tmp_path):
    """Two real "继续" turns must both render, however close together."""
    page = [_U1, _assistant(10), _U2, _assistant(130)]
    result = _run_js(
        tmp_path,
        f"const out = H.normalizeHistoryMessages({json.dumps(page)});\n"
        "console.log(JSON.stringify({ uuids: out.map(m => m.uuid) }));",
    )

    assert result["uuids"] == ["3cbc0364", "a10", "1c2a88c1", "a130"]


def test_repeated_user_text_survives_a_tight_lookback_window(tmp_path):
    """The old 4-message peephole dropped the second turn outright."""
    page = [_U1, _assistant(10), _U2]
    result = _run_js(
        tmp_path,
        f"const out = H.normalizeHistoryMessages({json.dumps(page)});\n"
        "console.log(JSON.stringify({ count: out.length }));",
    )

    assert result["count"] == 3


def test_identified_messages_are_deduplicated_by_identity(tmp_path):
    """A poll that re-delivers the same tail must not grow the transcript."""
    page = [_U1, _assistant(10), _U2, _assistant(130)]
    result = _run_js(
        tmp_path,
        f"const page = {json.dumps(page)};\n"
        "const base = H.normalizeHistoryMessages(page);\n"
        "const merged = H.mergeHistoryTail(base, H.normalizeHistoryMessages(page));\n"
        "console.log(JSON.stringify({ uuids: merged.map(m => m.uuid) }));",
    )

    assert result["uuids"] == ["3cbc0364", "a10", "1c2a88c1", "a130"]


def test_duplicate_page_entries_collapse_within_one_response(tmp_path):
    page = [_U1, _U1, _assistant(10)]
    result = _run_js(
        tmp_path,
        f"const out = H.normalizeHistoryMessages({json.dumps(page)});\n"
        "console.log(JSON.stringify({ uuids: out.map(m => m.uuid) }));",
    )

    assert result["uuids"] == ["3cbc0364", "a10"]


def test_merged_transcript_stays_in_chronological_order(tmp_path):
    """The reported bug: an old user turn appended after newer assistant output."""
    later = [_assistant(n) for n in range(130, 160, 2)]
    result = _run_js(
        tmp_path,
        f"let base = H.normalizeHistoryMessages({json.dumps([_U1, _assistant(10), _assistant(20)])});\n"
        f"for (const m of {json.dumps(later)}) base = H.mergeHistoryTail(base, [m]);\n"
        # A later poll re-delivers U2, long after U1 left any lookback window.
        f"base = H.mergeHistoryTail(base, H.normalizeHistoryMessages({json.dumps([_U2, _assistant(170)])}));\n"
        "const ts = base.map(m => m.timestamp);\n"
        "const inversions = ts.filter((t, i) => i > 0 && t < ts[i - 1]).length;\n"
        "console.log(JSON.stringify({ inversions, hasU2: base.some(m => m.uuid === '1c2a88c1') }));",
    )

    assert result["hasU2"] is True
    assert result["inversions"] == 0


def test_ordering_is_left_alone_when_the_server_order_is_already_sound(tmp_path):
    """Sorting must be a no-op for well-ordered pages, including missing stamps.

    tool_result rows sometimes arrive without a usable timestamp; they must stay
    attached to the assistant turn that produced them rather than floating.
    """
    page = [
        _assistant(10),
        {"role": "tool_result", "uuid": "t1", "content": "out"},
        _assistant(20),
    ]
    result = _run_js(
        tmp_path,
        f"const out = H.stableSortByTimestamp({json.dumps(page)});\n"
        "console.log(JSON.stringify({ uuids: out.map(m => m.uuid) }));",
    )

    assert result["uuids"] == ["a10", "t1", "a20"]


def test_local_echo_without_server_identity_still_merges(tmp_path):
    """Optimistic local rows have no server uuid and must be replaced, not doubled."""
    result = _run_js(
        tmp_path,
        "const base = [{ role: 'user', uuid: 'local:abc', content: '继续', "
        "timestamp: 1788175377000, _localSent: true }];\n"
        f"const merged = H.mergeHistoryTail(base, [{json.dumps(_U1)}]);\n"
        "console.log(JSON.stringify({ count: merged.length, uuid: merged[0].uuid, "
        "localSent: merged[0]._localSent }));",
    )

    assert result["count"] == 1
    assert result["uuid"] == "3cbc0364"
    assert "localSent" not in result or result["localSent"] is None


def test_upload_echo_merges_with_image_prompt(tmp_path):
    """The local echo carries the upload path; Claude logs "[Image #N]" + an image."""
    server = {"role": "user", "uuid": "srv-img", "content": "[Image #6]有时候会白屏",
              "images": ["data:image/png;base64,AAAA"], "timestamp": "2026-11-02T08:00:00Z"}
    result = _run_js(
        tmp_path,
        "const base = [{ role: 'user', uuid: 'local:img', _localSent: true, timestamp: 1, "
        "content: '/tmp/moss_uploads/1793606191_d054cacd.png\\n\\n有时候会白屏' }];\n"
        f"const merged = H.mergeHistoryTail(base, [{json.dumps(server, ensure_ascii=False)}]);\n"
        "console.log(JSON.stringify({ count: merged.length, uuid: merged[0].uuid, images: merged[0].images.length }));",
    )

    assert result == {"count": 1, "uuid": "srv-img", "images": 1}


def test_local_uuids_are_not_treated_as_server_identity(tmp_path):
    result = _run_js(
        tmp_path,
        "console.log(JSON.stringify({\n"
        "  local: H.hasServerIdentity({ uuid: 'local:abc' }),\n"
        "  server: H.hasServerIdentity({ uuid: '3cbc0364' }),\n"
        "  byId: H.hasServerIdentity({ id: 'm1' }),\n"
        "  bare: H.hasServerIdentity({ role: 'user', content: 'hi' }),\n"
        "}));",
    )

    assert result == {"local": False, "server": True, "byId": True, "bare": False}


def test_iso_and_epoch_timestamps_are_both_comparable(tmp_path):
    result = _run_js(
        tmp_path,
        "console.log(JSON.stringify({\n"
        "  epoch: H.messageTimeValue({ timestamp: 1788175377306 }),\n"
        "  iso: H.messageTimeValue({ timestamp: '2026-08-31T11:22:57.306Z' }),\n"
        "  missing: H.messageTimeValue({}),\n"
        "}));",
    )

    assert result["epoch"] == 1788175377306
    assert result["iso"] == 1788175377306
    assert result["missing"] is None


def test_poll_preserves_expansion_state(tmp_path):
    result = _run_js(tmp_path, """
const old = [{role:'assistant',uuid:'a',parts:[{type:'thinking',text:'x',_expanded:true}]},
             {role:'tool_result',uuid:'b',_expanded:false,images:['image']}];
const tail = [{role:'assistant',uuid:'a',parts:[{type:'thinking',text:'xy',_expanded:false}]},
              {role:'tool_result',uuid:'b',_expanded:true,images:['image']}];
const merged = H.mergeHistoryTail(old,tail);
console.log(JSON.stringify({thinking:merged[0].parts[0]._expanded,image:merged[1]._expanded}));
""")
    assert result == {'thinking': True, 'image': False}
