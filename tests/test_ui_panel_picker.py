"""The terminal-panel card turns a TUI picker into a clickable list, conversation excluded."""

import json
import pathlib
import shutil
import subprocess

import pytest

INDEX = pathlib.Path(__file__).resolve().parents[1] / "moss" / "static" / "index.html"

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


def _parse(text: str):
    src = INDEX.read_text(encoding="utf-8")
    fn = src[src.index("    function parseTuiPicker(text) {"):src.index("    const panelView = ref(null);")]
    script = (f"const parse = new Function({json.dumps(fn)} + '; return parseTuiPicker;')();"
              f"process.stdout.write(JSON.stringify(parse({json.dumps(text)})));")
    return json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout)


CODEX_MODEL_UNDER_A_REPLY = """\
• 下面是步骤：
  1. 打开 App
  2. 点设置

  Worked for 26s • 11:54 AM


  Select Model and Effort


  1. GPT-6.1-Sol            Latest workhorse model for coding and everyday work.
› 2. GPT-6-Astra (current)  Frontier intelligence for the most demanding work.
  3. GPT-6-Sol              Previous generation workhorse model.

  enter select · esc back"""


def test_codex_model_picker_without_the_conversation():
    view = _parse(CODEX_MODEL_UNDER_A_REPLY)
    assert view["title"] == ["Select Model and Effort"]
    assert [o["label"] for o in view["options"]] == ["GPT-6.1-Sol", "GPT-6-Astra", "GPT-6-Sol"]
    cur = view["options"][1]
    assert cur["cursor"] and cur["current"] and cur["desc"].startswith("Frontier")
    assert "打开 App" not in json.dumps(view, ensure_ascii=False)  # the reply's own numbered list is not the picker


def test_wrapped_description_and_default_marker():
    view = _parse("""\
  Update Model Permissions


  1. Ask for approval (default)  Read and edit workspace files, with approval
                                 required outside the workspace
› 2. Approve for me (current)    Only ask for unsafe actions

  enter select · esc back""")
    first = view["options"][0]
    assert first["label"] == "Ask for approval" and first["isDefault"]
    assert first["desc"].endswith("required outside the workspace")


def test_claude_picker_and_non_pickers():
    view = _parse("""\
● earlier reply

▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
 Select model
 Switch between Claude models.

 ❯ 1. Default (recommended)  Opus 4.8
   2. Sonnet                 Everyday tasks

 Enter to confirm · Esc to exit""")
    assert view["title"] == ["Select model", "Switch between Claude models."]
    assert view["options"][0]["cursor"]
    # A settings panel or a full-screen picker is not a numbered list: the card shows the screen.
    assert _parse(" /config\n Search settings...\n Auto-compact   true\n Esc to cancel") is None
    assert _parse(" Resume a previous session\n  › 3m ago   hi\n enter resume   esc exit") is None


@pytest.mark.parametrize('size', ['wide', 'short', 'narrow', 'scrolled', 'effort', 'narrow-effort'])
def test_real_codex_0172_model_and_effort_screens(size):
    captures = json.loads((INDEX.parents[2] / 'tests/fixtures/codex_model_screens.json').read_text())
    view = _parse(captures[size])
    assert view is not None
    assert len(view['options']) == (5 if 'effort' in size else 8)
    assert sum(o['cursor'] for o in view['options']) == 1
    assert all(o['label'] and o['desc'] for o in view['options'])
    assert view['title'][0].startswith('Select Reasoning Level' if 'effort' in size else 'Select Model and Effort')
    assert view['hasBelow'] == ('effort' not in size)
    assert view['hasAbove'] == (size == 'scrolled')
    if size == 'scrolled':
        assert view['options'][-1]['label'] == 'GPT-5.6-Luna'
        assert view['options'][-1]['cursor']
        assert view['options'][-1]['num'] == 10
    if 'effort' in size:
        assert view['options'][1]['isDefault']
        assert view['options'][1]['desc'] == 'Balances speed and reasoning depth for everyday tasks'


def test_model_list_with_only_unnumbered_rows():
    view = _parse('Select Model and Effort\n\n↑\n      Model A   Description A\n›     Model B   Description B\n↓\nenter select · esc back\n')
    assert [o['label'] for o in view['options']] == ['Model A', 'Model B']
    assert view['options'][1]['cursor']
    assert view['hasAbove'] and view['hasBelow']


def test_real_codex_dialog_detection_ignores_empty_screen_padding():
    src = INDEX.read_text()
    start = src.index('    const _PANEL_RE =')
    functions = src[start:src.index('    async function detectPanelNow()', start)]
    captures = json.loads((INDEX.parents[2] / 'tests/fixtures/codex_model_screens.json').read_text())
    script = functions + '\nconst captures = ' + json.dumps(captures) + ';\n'
    script += "for (const text of Object.values(captures)) if (!screenHasDialog(text)) throw new Error('missed dialog');"
    subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)


def test_real_agy_panels_detected_and_structured_controls_parsed():
    src = INDEX.read_text()
    start = src.index('    const _PANEL_RE =')
    functions = src[start:src.index('    async function detectPanelNow()', start)]
    captures = json.loads((INDEX.parents[2] / 'tests/fixtures/agy_dialog_screens.json').read_text())
    script = functions + '\nconst captures = ' + json.dumps(captures) + ';\n'
    script += "for (const [name, d] of Object.entries(captures)) if (!screenHasDialog(d.ansi)) throw new Error('missed AGY dialog: ' + name);\n"
    script += "if (screenHasDialog('ordinary assistant output\\n? for shortcuts\\nMOSS · Gemini · idle')) throw new Error('false dialog');\n"
    script += "if (screenHasDialog('──────────────────────────────\\n>\\n──────────────────────────────\\n? for shortcuts\\n  esc to cancel  12s · Gemini 3.1 Pro')) throw new Error('false dialog on agy running footer');\n"
    subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)

    # Structured AGY /model: options + Effort slider + searchable
    model_view = _parse(captures['/model']['ansi'])
    assert model_view is not None
    assert model_view['kind'] == 'agy_model'
    assert model_view['title'] == ['Switch Model']
    assert model_view['searchable'] is True
    assert len(model_view['options']) == 8
    cur = next(o for o in model_view['options'] if o['cursor'])
    assert cur['label'] == 'Gemini 3.1 Pro' and cur['current'] is True and '512K' in cur['desc']
    assert model_view['slider']['label'] == 'Effort'
    assert model_view['slider']['options'] == ['low', 'high']
    assert model_view['slider']['activeIndex'] == 0
    assert 'Faster responses' in model_view['slider']['desc']

    # Structured AGY /effort: standalone slider
    effort_view = _parse(captures['/effort']['ansi'])
    assert effort_view is not None
    assert effort_view['kind'] == 'agy_effort'
    assert effort_view['slider']['options'] == ['low', 'high']
    assert effort_view['slider']['activeIndex'] == 0

    # Structured AGY /permissions: unnumbered scope picker
    perm_view = _parse(captures['/permissions']['ansi'])
    assert perm_view is not None
    assert perm_view['kind'] == 'agy_list'
    assert [o['label'] for o in perm_view['options']] == ['Project', 'Shared with Antigravity', 'Global']
    assert perm_view['options'][0]['cursor'] is True
    assert 'highest priority' in perm_view['footerDesc']

    # Structured AGY /config: searchable toggleable Settings rows
    cfg_view = _parse(captures['/config']['ansi'])
    assert cfg_view is not None
    assert cfg_view['kind'] == 'agy_config'
    assert cfg_view['searchable'] is True
    assert cfg_view['options'][0]['label'] == 'Agent Mode'
    assert cfg_view['options'][0]['value'] == 'default'
    assert cfg_view['options'][0]['toggleable'] is True
    assert cfg_view['hasBelow'] is True

    # Structured AGY /approval: command preview + numbered choices
    appr_view = _parse(captures['/approval']['ansi'])
    assert appr_view is not None
    assert 'printf MOSS_APPROVAL_OK' in appr_view['command']
    assert len(appr_view['options']) == 4

    # Free-form/complex screens stay native text view (null)
    for raw_name in ('/help', '/context', '/mcp', '/resume', '/skills'):
        assert _parse(captures[raw_name]['ansi']) is None, f"{raw_name} should stay native text"


def test_real_agy_wrapped_and_clipped_dialog_hints():
    src = INDEX.read_text()
    start = src.index('    const _PANEL_RE =')
    functions = src[start:src.index('    async function detectPanelNow()', start)]
    captures = json.loads((INDEX.parents[2] / 'tests/fixtures/agy_dialog_sizes.json').read_text())
    script = functions + '\nconst captures = ' + json.dumps(captures) + ';\n'
    script += "for (const [k,v] of Object.entries(captures)) if (!screenHasDialog(v.ansi)) throw new Error('missed ' + k);"
    subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)

    # Narrow/short /model captures still parse pagination & Effort slider cleanly
    narrow_model = _parse(captures['narrow/model']['ansi'])
    assert narrow_model is not None
    assert narrow_model['kind'] == 'agy_model'
    assert narrow_model['hasAbove'] is True
    assert narrow_model['hasBelow'] is False
    assert narrow_model['slider']['options'] == ['low', 'high']


@pytest.mark.parametrize('track,expected_idx', [
    ('  Effort  ◂      ◉──────────○──────────○──────────○      ▸', 0),
    ('  Effort  ◂      ●━━━━━━━━━━◉──────────○──────────○      ▸', 1),
    ('  Effort  ◂      ●━━━━━━━━━━●━━━━━━━━━━◉──────────○      ▸', 2),
    ('  Effort  ◂      ●━━━━━━━━━━●━━━━━━━━━━●━━━━━━━━━━◉      ▸', 3),
])
def test_agy_four_stop_effort_slider_tracks_filled_circle_stops(track, expected_idx):
    screen = (
        '────────────────────────────────────────────────────────────\n'
        '>\n'
        '────────────────────────────────────────────────────────────\n'
        'Switch Model\n'
        '  Search:\n'
        '          ────────────────────\n'
        '> Gemini Neon       (current)\n'
        '  Gemini Carbon\n'
        f'{track}\n'
        '                low      medium      high       xhigh\n'
        '            Deeper reasoning\n'
        'Keyboard: ↑/↓ Navigate  ←/→ Effort  enter Select  esc Go Back\n'
    )
    view = _parse(screen)
    assert view is not None
    assert view['slider']['options'] == ['low', 'medium', 'high', 'xhigh']
    assert view['slider']['activeIndex'] == expected_idx


def test_mobile_terminal_caches_pane_target_and_returns_inline_capture(monkeypatch):
    from fastapi.testclient import TestClient
    from moss.app import app
    from moss.api import terminal as term_api

    with term_api._TARGET_CACHE_LOCK:
        term_api._TARGET_CACHE.clear()

    resolve_calls = []
    sent_cmds = []

    def fake_mobile_name(request, *, write=False):
        resolve_calls.append((request.headers.get("x-moss-user-id"), write))
        return "%22"

    class _Done:
        def __init__(self, stdout=""):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    def fake_run(cmd, **kwargs):
        sent_cmds.append(cmd)
        if cmd[:2] == ["tmux", "capture-pane"]:
            return _Done("Switch Model\n> Gemini Neon\n")
        return _Done("")

    monkeypatch.setattr(term_api, "_mobile_tmux_name", fake_mobile_name)
    monkeypatch.setattr("subprocess.run", fake_run)

    client = TestClient(app)
    headers = {"X-MOSS-User-Id": "user:alice", "X-MOSS-Username": "alice"}

    # Two captures hit _mobile_tmux_name only once (cached)
    r1 = client.get("/terminal/mobile/capture?mode=remote&session=s1&harness=agy&lines=1", headers=headers)
    r2 = client.get("/terminal/mobile/capture?mode=remote&session=s1&harness=agy&lines=1", headers=headers)
    assert r1.status_code == 200 and r2.status_code == 200
    assert resolve_calls == [("user:alice", False)]

    # Input batches multiple keys into ONE tmux send-keys and returns inline capture
    r3 = client.post(
        "/terminal/mobile/input?mode=remote&session=s1&harness=agy",
        headers=headers,
        json={"keys": ["Down", "Right"], "capture": True, "captureDelayMs": 0, "captureLines": 1},
    )
    assert r3.status_code == 200
    data = r3.json()
    assert data["success"] is True
    assert "Switch Model" in data["content"]
    assert ["tmux", "send-keys", "-t", "%22", "Down", "Right"] in sent_cmds
    # Separate write cache key, cached on subsequent writes
    r4 = client.post(
        "/terminal/mobile/input?mode=remote&session=s1&harness=agy",
        headers=headers,
        json={"keys": ["Left"], "capture": True, "captureDelayMs": 0},
    )
    assert r4.status_code == 200
    assert resolve_calls == [("user:alice", False), ("user:alice", True)]


def test_ttyd_attach_script_resets_manual_window_size_on_attach():
    script = (INDEX.parents[2] / "scripts" / "ttyd_attach_session.sh").read_text(encoding="utf-8")
    assert "set-window-option -t \"$win_id\" window-size latest" in script
    assert "set-option -sg escape-time 10" in script
    assert "list-clients" in script
    res = subprocess.run(["bash", "-n", str(INDEX.parents[2] / "scripts" / "ttyd_attach_session.sh")],
                         capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_clipped_agy_model_dialog_after_tmux_resize_still_detected_and_exited_is_not():
    """Regression: shrinking a 64-row AGY pane to 24 rows truncates below Search: until redraw.
    screenHasDialog must keep returning true so the live ttyd overlay does not close & reconnect."""
    src = INDEX.read_text(encoding="utf-8")
    start = src.index('    const _PANEL_RE =')
    functions = src[start:src.index('    async function detectPanelNow()', start)]
    clipped_model = "\n".join([
        "─" * 100,
        ">",
        "─" * 100,
        "Switch Model",
        "",
        "  Search:",
        "          ────────────────────",
    ])
    exited_model = "\n".join([
        "> /model",
        "  ⎿  Exited /model command",
        "",
        "─" * 100,
        ">",
        "─" * 100,
        "? for shortcuts                                         accept-edits · Gemini Neon · high",
    ])
    script = (
        functions
        + f"\nconst clipped = {json.dumps(clipped_model)};\n"
        + f"const exited = {json.dumps(exited_model)};\n"
        + "if (!screenHasDialog(clipped)) throw new Error('clipped /model should still be detected as dialog');\n"
        + "if (screenHasDialog(exited)) throw new Error('exited /model must not be detected as dialog');\n"
    )
    subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)


def test_terminal_bridge_injects_key_notify_and_embedded_overlay_suppression():
    from moss.api.terminal import _inject_terminal_bridge

    html = b"<html><head><title>ttyd</title></head><body></body></html>"
    injected = _inject_terminal_bridge(html).decode("utf-8")
    assert "moss:panel-terminal-key" in injected
    assert "embedded=1" in injected
    assert "xx-large" in injected
    assert "Escape" in injected


def test_detect_panel_now_uses_visible_screen_and_respects_reopen_mute():
    src = INDEX.read_text(encoding="utf-8")
    fn = src[src.index("    async function detectPanelNow()"):src.index("    // Show only the dialog")]
    assert "&lines=1" in fn
    assert "&lines=40" not in fn
    assert "panelReopenMuteUntil" in fn


def test_agy_multiline_prompt_and_wrapped_running_footer_never_false_trigger_panel():
    """Regression: pasting a multi-line/image-path prompt into AGY's composer box
    with 'esc to cancel' at the bottom must NOT trigger the live terminal overlay."""
    src = INDEX.read_text(encoding="utf-8")
    start = src.index('    const _PANEL_RE =')
    functions = src[start:src.index('    async function detectPanelNow()', start)]
    multiline_running = "\n".join([
        "─" * 100,
        "> /tmp/moss_uploads/1798440923_e8c6f609.png",
        "",
        "  然后，我看到claude在左栏的显示跟其他的不一样，请你统一",
        "─" * 100,
        "esc to cancel",
    ])
    wrapped_footer = "\n".join([
        "○ Thought for 12s",
        "⣯  Running command...",
        "esc to cancel",
        "accept-edits · Gemini Neon · high",
    ])
    real_claude_dialog = "\n".join([
        "▔" * 40,
        " Select model",
        " ❯ 1. Opus 5.5",
        "   2. Sonnet 5.5",
        " Enter to confirm · Esc to cancel",
    ])
    script = (
        functions
        + f"\nif (screenHasDialog({json.dumps(multiline_running)})) throw new Error('multiline AGY composer false-triggered dialog');\n"
        + f"if (screenHasDialog({json.dumps(wrapped_footer)})) throw new Error('wrapped AGY running footer false-triggered dialog');\n"
        + f"if (!screenHasDialog({json.dumps(real_claude_dialog)})) throw new Error('real Claude dialog must still be detected');\n"
    )
    subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)


def test_agy_slash_autocomplete_on_pasted_image_path_never_triggers_panel():
    """Regression: pasting '/tmp/...' at col 0 makes AGY render a transient slash
    autocomplete dropdown ('No matches / ↑/↓ Navigate · enter Select · tab Complete / esc to cancel').
    screenHasDialog must NOT mistake this autocomplete for a blocking TUI modal,
    while real AGY /model & permission dialogs must still trigger."""
    src = INDEX.read_text(encoding="utf-8")
    start = src.index('    const _PANEL_RE =')
    functions = src[start:src.index('    async function detectPanelNow()', start)]
    captured_autocomplete = "\n".join([
        "─" * 119,
        "> /tmp/moss_uploads/1798448674_f584d429.png",
        "",
        "  还是不顺眼",
        "─" * 119,
        "   No matches",
        "",
        "  ↑/↓ Navigate · enter Select · tab Complete",
        "esc to cancel                                                                                              accept-edits",
    ])
    long_composer_running = "\n".join([
        "─" * 119,
        "> first line",
        *[f"  wrapped line {i}" for i in range(15)],
        "─" * 119,
        "esc to cancel                                                                         accept-edits · Gemini Neon · high",
    ])
    real_agy_model = "\n".join([
        "─" * 119,
        "> /model",
        "─" * 119,
        "Switch Model",
        "Search: neon",
        "─" * 40,
        "Keyboard: ↑/↓ Navigate · ←/→ Effort · enter Select · esc close",
    ])
    real_agy_permission = "\n".join([
        "─" * 119,
        ">",
        "─" * 119,
        "Requesting permission for: run_command",
        "1. Allow once",
        "2. Always allow",
        "esc to cancel",
    ])
    script = (
        functions
        + f"\nif (screenHasDialog({json.dumps(captured_autocomplete)})) throw new Error('AGY inline autocomplete false-triggered panel');\n"
        + f"if (screenHasDialog({json.dumps(long_composer_running)})) throw new Error('long AGY composer false-triggered panel');\n"
        + f"if (!screenHasDialog({json.dumps(real_agy_model)})) throw new Error('real AGY /model dialog must still trigger panel');\n"
        + f"if (!screenHasDialog({json.dumps(real_agy_permission)})) throw new Error('real AGY permission dialog must still trigger panel');\n"
    )
    subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)


def test_send_message_never_starts_non_codex_attachment_prompt_with_slash():
    src = INDEX.read_text(encoding="utf-8")
    send_fn = src[src.index("    function sendMessage()"):src.index("      const sendSig =", src.index("    function sendMessage()"))]
    assert "msg = msg + '\\n\\n' + attachBlock;" in send_fn
    assert "请查看图片：" in send_fn
    assert "panelReopenMuteUntil = Math.max(panelReopenMuteUntil, Date.now() + 1800);" in send_fn
