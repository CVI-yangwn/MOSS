import os
import shutil
from pathlib import Path
from urllib.parse import urlsplit

import pytest


playwright = pytest.importorskip('playwright.sync_api')
STATIC = Path(__file__).parents[1] / 'moss' / 'static'
SESSION = {
    'sessionId': 'fixture', 'harness': 'claude', 'alive': True, 'accessLevel': 'write',
    'inTmux': 'demo', 'tmuxSession': 'demo', 'cwd': '/demo', 'cwdShort': 'demo',
    'ownerUserId': 'user:demo', 'messageCount': 36,
}
RESPONSES = {
    '/api/auth/me': {'username': 'demo', 'user_id': 'user:demo', 'authenticated': True, 'config_mode_chosen': True},
    '/api/auth/session-groups': {'ok': True, 'groups': []},
    '/api/agent/sessions': [SESSION],
    '/api/agent/sessions/fixture': SESSION,
    '/api/tmux/sessions': [{'name': 'demo', 'agentType': 'claude', 'hasAgent': True, 'agentSession': SESSION}],
    '/api/tmux/tree': [{'name': 'demo', 'windows': [{'index': 0, 'name': 'main', 'agent': SESSION}]}],
    '/api/agent/sessions/fixture/history': {
        'success': True,
        'messages': [
            {'role': 'assistant' if index % 2 else 'user', 'uuid': str(index), 'content': f'消息 {index}'}
            for index in range(36)
        ],
    },
}


def serve_fixture(route):
    path = urlsplit(route.request.url).path
    if path == '/':
        return route.fulfill(path=STATIC / 'index.html')
    if path.startswith('/static/'):
        asset = (STATIC / path.removeprefix('/static/')).resolve()
        if asset.is_relative_to(STATIC.resolve()) and asset.is_file():
            return route.fulfill(path=asset)
        return route.fulfill(status=404)
    route.fulfill(json=RESPONSES.get(path, {}))


@pytest.fixture(scope='module')
def browser():
    with playwright.sync_playwright() as engine:
        executable = os.getenv('MOSS_TEST_CHROMIUM') or shutil.which('google-chrome') or engine.chromium.executable_path
        if not Path(executable).is_file() or not hasattr(playwright.Page, 'route_web_socket'):
            pytest.skip('Chromium and Playwright 1.48+ required for offline browser tests')
        instance = engine.chromium.launch(executable_path=executable)
        yield instance
        instance.close()


@pytest.fixture(params=[1440, 390])
def page(browser, request):
    mobile = request.param == 390
    page = browser.new_page(viewport={'width': request.param, 'height': 720}, has_touch=mobile, is_mobile=mobile)
    if mobile:
        page.add_init_script('''localStorage.setItem('moss_theme', JSON.stringify('daylight'))''')
    page.set_default_timeout(5000)
    page.route('**/*', serve_fixture)
    page.route_web_socket('**/*', lambda socket: None)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto('http://moss.test/?session=fixture&harness=claude')
    page.locator('#app:not([inert])').wait_for()
    page.locator('#session-panel-chat .msg').first.wait_for()
    yield page
    errors.extend(page.evaluate('window.__mossVueErrors || []'))
    page.close()
    assert not errors
