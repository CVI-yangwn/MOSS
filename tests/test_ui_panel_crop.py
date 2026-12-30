"""The terminal-panel card shows the dialog only, never the conversation above it."""

import json
import pathlib
import shutil
import subprocess

import pytest

INDEX = pathlib.Path(__file__).resolve().parents[1] / "moss" / "static" / "index.html"

CODEX_MODEL = """\
  60

  Worked for 26s • 11:54 AM


  Select Model and Effort


  1. GPT-6.1-Sol            Latest workhorse model for coding and everyday work.
› 2. GPT-6-Astra (current)  Frontier intelligence for the most demanding work.
  3. GPT-6-Sol              Previous generation workhorse model.

  enter select · esc back"""

CODEX_PERMISSIONS = """\
• Hi there!

  Worked for 29s • 11:53 AM


  Update Model Permissions


  1. Ask for approval          Read and edit workspace files, with approval required for
                               workspace
› 2. Approve for me (current)  Only ask for actions detected as potentially unsafe

  enter select · esc back"""

CLAUDE_MODEL = """\
● some earlier reply text

▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
 Select model
 ❯ 1. Default (recommended)
 Enter to confirm · Esc to exit"""


def _crop(text: str) -> str:
    src = INDEX.read_text(encoding="utf-8")
    start = src.index("    function cropTuiDialog(text) {")
    fn = src[start:src.index("\n    }\n", start) + 6]
    script = (f"const crop = new Function({json.dumps(fn)} + '; return cropTuiDialog;')();"
              f"process.stdout.write(crop({json.dumps(text)}).replace(/\\x1b\\[[0-9;?]*[A-Za-z]/g, ''));")
    return subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
@pytest.mark.parametrize("screen, first, gone", [
    (CODEX_MODEL, "Select Model and Effort", ["Worked for", "60"]),
    (CODEX_PERMISSIONS, "Update Model Permissions", ["Hi there", "Worked for"]),
    (CLAUDE_MODEL, "Select model", ["earlier reply"]),
])
def test_panel_shows_only_the_dialog(screen, first, gone):
    out = _crop(screen)
    assert out.splitlines()[0].strip() == first
    for text in gone:
        assert text not in out


@pytest.mark.skipif(not shutil.which('node'), reason='node not installed')
@pytest.mark.parametrize('size', ['wide', 'short', 'narrow', 'scrolled', 'effort', 'narrow-effort'])
def test_real_codex_raw_fallback_keeps_the_complete_dialog(size):
    captures = json.loads((INDEX.parents[2] / 'tests/fixtures/codex_model_screens.json').read_text())
    out = _crop(captures[size])
    assert out.lstrip().startswith('Select ')
    assert 'Tip:' not in out and 'OpenAI Codex' not in out
    assert 'esc back' in out
    assert ('GPT-5.6-Luna' if size == 'scrolled' else 'Medium' if 'effort' in size else 'GPT-6.2-Sol') in out


@pytest.mark.parametrize('command', ['/help','/model','/effort','/config','/permissions','/resume','/skills','/context','/mcp'])
def test_real_agy_panels_exclude_history_and_statusline(command):
    captures = json.loads((INDEX.parents[2] / 'tests/fixtures/agy_dialog_screens.json').read_text())
    out = _crop(captures[command]['ansi'])
    assert 'First native window prompt.' not in out
    assert 'AGY_ADAPTER_SMOKE_OK' not in out or command == '/resume'
    assert 'MOSS ·' not in out and 'Antigravity CLI 1.5.25' not in out
    assert 'esc ' in out.lower()
    if command == '/model':
        assert 'Gemini 3.1 Pro' in out and 'Effort' in out
    if command == '/effort':
        assert 'Set Effort' in out and 'low' in out and 'high' in out


def test_native_agy_approval_keeps_the_command_and_choices():
    captures=json.loads((INDEX.parents[2]/'tests/fixtures/agy_dialog_screens.json').read_text())
    out=_crop(captures['/approval']['ansi'])
    assert out.startswith('Command') and 'Requesting permission for:' in out
    assert 'printf MOSS_APPROVAL_OK > tool-proof' in out and '4. No, cancel' in out
    assert 'First native window prompt.' not in out and 'MOSS ·' not in out


@pytest.mark.parametrize('size', ['wide','short','narrow','narrow-short'])
@pytest.mark.parametrize('command,title', [('/model','Switch Model'),('/effort','Set Effort'),('/help','Antigravity CLI')])
def test_real_agy_short_and_narrow_dialogs_keep_only_the_panel(size,command,title):
    captures=json.loads((INDEX.parents[2]/'tests/fixtures/agy_dialog_sizes.json').read_text())
    out=_crop(captures[size+command]['ansi'])
    assert out.lstrip().startswith(title)
    assert 'BROWSER_NEW_CHAT_PROMPT' not in out and 'Exited /' not in out and 'MOSS ·' not in out
    if command != '/help':assert 'esc Go Back' in out
