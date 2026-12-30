"""Check the shipped /model UI against an isolated Codex TUI.

Run: python3 scripts/check_codex_model_picker.py
Requires tmux, Codex CLI and Playwright Chromium. Uses a temporary CODEX_HOME,
a separate tmux server and a dummy local model provider; never attaches to an
existing user session. No model completion is requested. Screenshots go to /tmp.
Set MOSS_TEST_CHROMIUM to override the browser executable.
"""
import json
import mimetypes
import os
import subprocess
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse, unquote
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / 'moss/static/index.html').read_text()
CHROME = os.environ.get('MOSS_TEST_CHROMIUM') or next((str(p) for p in (Path.home() / '.cache/ms-playwright').glob('chromium_headless_shell-*/**/chrome-headless-shell')), None)
CODEX = shutil.which('codex')
if not CODEX:
    raise SystemExit('Codex CLI is required')
scratch = Path(tempfile.mkdtemp(prefix='moss-model-browser-'))
home, work = scratch / 'codex', scratch / 'project'
home.mkdir(); work.mkdir()
socket = 'moss-model-' + str(os.getpid())
(home / 'config.toml').write_text('''model = "gpt-6.2-sol"
model_provider = "fixture"
check_for_update_on_startup = false
[model_providers.fixture]
name = "Fixture"
base_url = "http://127.0.0.1:9/v1"
wire_api = "responses"
requires_openai_auth = false
''' + f'\n[projects.{json.dumps(str(work))}]\ntrust_level = "trusted"\n')

def tmux(*args, **kwargs):
    return subprocess.run(['tmux', '-L', socket, *args], capture_output=True, text=True, check=True, **kwargs).stdout

def prompt(text):
    tmux('load-buffer', '-b', 'fixture-input', '-', input=text)
    tmux('send-keys', '-t', 'probe', 'C-a', 'C-k', 'C-u')
    tmux('paste-buffer', '-p', '-r', '-b', 'fixture-input', '-t', 'probe', '-d')
    time.sleep(0.2)
    tmux('send-keys', '-t', 'probe', 'Enter')

def screen():
    return tmux('capture-pane', '-epJt', 'probe', '-S', '-1')

def run(browser, viewport, terminal_width):
    tmux('resize-window', '-t', 'probe', '-x', str(terminal_width), '-y', '40')
    context = browser.new_context(viewport=viewport)
    page = context.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    state = {'fail_capture': False, 'inputs': []}
    session = {'sessionId': 'fixture-model', 'harness': 'codex', 'kind': 'codex', 'alive': True,
               'tmuxSession': 'probe:0', 'inTmux': 'probe:0', 'cwd': str(work), 'accessLevel': 'write', 'messageCount': 0}

    def route(r):
        request = r.request
        path = unquote(urlparse(request.url).path)
        if path == '/':
            r.fulfill(status=200, content_type='text/html', body=HTML); return
        if path.startswith('/static/'):
            file = ROOT / 'moss' / path.lstrip('/')
            r.fulfill(status=200 if file.is_file() else 404, content_type=mimetypes.guess_type(file)[0] or 'application/octet-stream', body=file.read_bytes() if file.is_file() else b''); return
        payload = {}
        if path == '/api/auth/me':
            payload = {'userId': 'user:fixture', 'username': 'fixture', 'authenticated': True, 'isAdmin': True}
        elif path == '/api/auth/preferences':
            payload = {'showSharedSessions': True, 'showTuiSessions': True}
        elif path == '/api/agent/sessions': payload = [session]
        elif path == '/api/agent/sessions/fixture-model': payload = session
        elif path == '/api/tmux/tree':
            payload = [{'name': 'probe', 'windows': [{'index': 0, 'name': 'model', 'cwd': str(work), 'agent': {'sessionId': 'fixture-model', 'harness': 'codex'}}]}]
        elif path.endswith('/history'):
            payload = {'success': True, 'sessionId': 'fixture-model', 'messages': [], 'hasMore': False}
        elif path == '/api/sessions/fixture-model/input':
            body = request.post_data_json
            assert body == {'text': '/model'}, body
            prompt('/model')
            payload = {'success': True, 'method': 'fixture-tmux-paste'}
        elif path == '/terminal/mobile/capture':
            if state['fail_capture']:
                r.fulfill(status=503, content_type='application/json', body=json.dumps({'success': False, 'error': 'fixture capture unavailable'})); return
            payload = {'success': True, 'content': screen(), 'name': 'probe:0.0'}
        elif path == '/terminal/mobile/input':
            body = request.post_data_json
            state['inputs'].append(body)
            assert 'keys' in body, body
            for key in body['keys']:
                tmux('send-keys', '-t', 'probe', key)
            payload = {'success': True}
        elif path in ('/api/tmux/sessions', '/worker/v1/events', '/api/skills'): payload = []
        elif path == '/api/auth/session-pins': payload = {'pins': []}
        elif path == '/api/auth/session-archives': payload = {'archives': []}
        elif path == '/api/auth/session-groups': payload = {'groups': []}
        elif path == '/api/collab/rooms': payload = {'rooms': []}
        r.fulfill(status=200, content_type='application/json', body=json.dumps(payload))

    page.route('**/*', route)
    page.route_web_socket('**/*', lambda ws: ws.close())
    page.goto('http://moss-model.test/?session=fixture-model&harness=codex', wait_until='domcontentloaded')
    page.locator('#app:not([inert])').wait_for(timeout=15000)
    page.locator('.main-header [title="Copy session id: fixture-model"]').wait_for(state='attached')
    composer = page.locator('textarea').filter(visible=True).first
    composer.fill('/model')
    page.get_by_role('button', name='Send message', exact=True).click()
    panel = page.get_by_role('dialog', name='Terminal dialog')
    panel.locator('.tui-pick-title').filter(has_text='Select Model and Effort').wait_for(timeout=12000)
    assert panel.get_by_role('option').count() == 8
    assert panel.locator('.tui-pick-desc').first.inner_text()
    panel.get_by_role('button', name='↓ 查看下面的选项').click()
    page.wait_for_function("document.querySelector('.tui-pick-page')?.textContent.includes('上面的')")
    panel.get_by_role('button', name='↓ 查看下面的选项').click()
    panel.get_by_role('option').filter(has_text='GPT-5.6-Luna').wait_for()
    assert 'GPT-5.6-Luna' in panel.locator('.tui-pick-label').all_text_contents()[-1]
    assert 'Select Model and Effort' in panel.inner_text()
    panel.get_by_role('button', name='↑ 查看上面的选项').click()
    page.wait_for_function("!!document.querySelector('.tui-pick-label')?.textContent.includes('GPT-6.2-Astra')")
    panel.get_by_role('option').filter(has_text='GPT-6.2-Astra').click()
    panel.locator('.tui-pick-title').filter(has_text='Select Reasoning Level for GPT-6.2-Astra').wait_for()
    page.screenshot(path='/tmp/moss-model-' + str(viewport['width']) + '.png')
    assert panel.locator('.tui-pick-desc').count() >= 3
    state['fail_capture'] = True
    panel.get_by_role('alert').wait_for(timeout=3000)
    assert 'fixture capture unavailable' in panel.get_by_role('alert').inner_text()
    assert panel.get_by_role('option').count() >= 3
    state['fail_capture'] = False
    panel.get_by_role('button', name='重试', exact=True).click()
    panel.get_by_role('alert').wait_for(state='detached')
    panel.get_by_role('option').filter(has=page.locator('.tui-pick-label', has_text='High')).first.click()
    panel.wait_for(state='detached', timeout=5000)
    assert 'gpt-6.2-astra' in screen().lower(), screen()
    assert not errors, errors
    print(json.dumps({'viewport': viewport, 'terminal_width': terminal_width, 'model_and_effort_selected': True, 'capture_error_recovered': True, 'errors': errors}), flush=True)
    context.close()

try:
    tmux('new-session', '-d', '-s', 'probe', '-x', '140', '-y', '40', '-c', str(work),
         'env', '-u', 'HTTP_PROXY', '-u', 'HTTPS_PROXY', '-u', 'ALL_PROXY', '-u', 'http_proxy', '-u', 'https_proxy', '-u', 'all_proxy',
         'CODEX_HOME=' + str(home), 'OPENAI_API_KEY=fixture', 'NO_PROXY=*', 'no_proxy=*',
         CODEX, '--no-alt-screen')
    time.sleep(4)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=str(CHROME), args=['--no-sandbox'])
        run(browser, {'width': 1440, 'height': 1000}, 140)
        run(browser, {'width': 430, 'height': 932}, 60)
        browser.close()
finally:
    subprocess.run(['tmux', '-L', socket, 'kill-server'], capture_output=True)
