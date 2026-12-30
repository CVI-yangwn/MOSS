import pytest

from ui_browser import RESPONSES, SESSION, browser, page, playwright


def test_takeover_rechecks_same_account_after_login_in_another_tab(page, monkeypatch):
    account = {**RESPONSES['/api/auth/me'], 'authenticated': False, 'default_username': 'demo'}
    monkeypatch.setitem(RESPONSES, '/api/auth/me', account)
    page.reload()
    page.locator('#session-panel-chat .msg').first.wait_for()
    playwright.expect(page.locator('.sidebar-user-state')).to_have_text('本机默认')
    account['authenticated'] = True
    page.locator('.header-more-btn').click()
    action = page.get_by_role('menuitem', name='无损接管…', exact=True)
    playwright.expect(action).to_be_enabled()
    assert not page.locator('.sidebar-user-state').count()
    action.click()
    playwright.expect(page.get_by_role('dialog', name='跨 Harness 无损接管')).to_be_visible()


@pytest.mark.parametrize('entry', ['menu', 'sidebar'])
def test_takeover_default_account_login_preserves_conversation(page, monkeypatch, entry):
    account = {**RESPONSES['/api/auth/me'], 'authenticated': False, 'default_username': 'demo'}
    monkeypatch.setitem(RESPONSES, '/api/auth/me', account)

    def accept_login(route):
        assert route.request.post_data_json == {'username': 'demo'}
        account['authenticated'] = True
        route.fulfill(json={'ok': True, 'user': account})

    page.route('**/api/auth/login', accept_login)
    page.reload()
    page.locator('#session-panel-chat .msg').first.wait_for()
    draft = page.get_by_label('Message to agent', exact=True)
    draft.fill('尚未发送')
    if entry == 'menu':
        page.locator('.header-more-btn').click()
        page.get_by_role('menuitem', name='登录 MOSS…').click()
    else:
        if page.viewport_size['width'] == 390:
            page.get_by_role('button', name='Open sessions').click()
        page.locator('.sidebar-user').click()
    dialog = page.get_by_role('dialog', name='Switch MOSS user')
    dialog.get_by_role('textbox').fill('demo')
    dialog.get_by_role('button', name='登录', exact=True).click()
    if entry == 'sidebar':
        playwright.expect(dialog).not_to_be_visible()
        if page.viewport_size['width'] == 390:
            page.locator('.sidebar-overlay.show').click(position={'x': 380, 'y': 200})
        page.locator('.header-more-btn').click()
    playwright.expect(page.get_by_role('menuitem', name='无损接管…', exact=True)).to_be_enabled()
    assert draft.input_value() == '尚未发送'
    assert not page.locator('.takeover-modal').is_visible()


def test_takeover_recheck_error_and_account_change_do_not_enable_takeover(page):
    menu = page.locator('.header-more-btn')
    action = page.get_by_role('menuitem', name='无损接管…', exact=True)
    page.route('**/api/auth/me', lambda route: route.fulfill(status=503, json={}), times=1)
    menu.click()
    playwright.expect(action).to_contain_text('无法确认登录状态')
    assert action.is_disabled() and not page.locator('.takeover-login').count()
    page.keyboard.press('Escape')
    other = {**RESPONSES['/api/auth/me'], 'user_id': 'user:other', 'username': 'other', 'role': 'admin'}
    page.route('**/api/auth/me', lambda route: route.fulfill(json=other), times=1)
    menu.click()
    playwright.expect(action).to_contain_text('账号已切换')
    assert action.is_disabled() and page.locator('.sidebar-user-name').inner_text() == 'demo'
    page.keyboard.press('Escape')
    menu.click()
    playwright.expect(action).to_be_enabled()


def test_takeover_without_native_fork_requires_confirmation(page):
    requests = []

    def capture_fork(route):
        requests.append(route.request.post_data_json)
        route.fulfill(status=409, json={'success': False, 'error': '模拟停止'})

    page.route('**/api/agent/sessions/fixture/fork?harness=claude', capture_fork)
    page.locator('.header-more-btn').click()
    menu = page.locator('#header-session-menu')
    action = menu.get_by_role('menuitem', name='无损接管…', exact=True)
    playwright.expect(action).to_be_in_viewport(ratio=1)
    action.click()
    dialog = page.get_by_role('dialog', name='跨 Harness 无损接管')
    dialog.get_by_role('button', name='Codex').click()
    dialog.locator('#takeover-note').fill('只核对测试')
    submit = dialog.get_by_role('button', name='创建接管会话')
    assert submit.is_disabled() and not requests
    dialog.get_by_role('checkbox').check()
    with page.expect_response('**/api/agent/sessions/fixture/fork?harness=claude'):
        submit.click()
    assert len(requests) == 1
    assert requests[0]['forkMode'] == 'takeover' and requests[0]['forkHarness'] == 'codex'
    assert requests[0]['prompt'] == '只核对测试'


@pytest.mark.parametrize('user, session, reason', [
    ({'authenticated': False}, {}, '登录 MOSS'),
    ({}, {'ownerUserId': 'user:other'}, '仅会话所有者或管理员'),
    ({}, {'fleetNodeId': 'remote'}, '源会话所在节点'),
    ({}, {'pendingThread': True}, '独立的历史 ID'),
])
def test_takeover_explains_why_unavailable_beside_cross_fork(page, monkeypatch, user, session, reason):
    monkeypatch.setitem(RESPONSES, '/api/auth/me', {**RESPONSES['/api/auth/me'], **user})
    for key, value in {**session, 'capabilities': {'fork': True}}.items():
        monkeypatch.setitem(SESSION, key, value)
    page.reload()
    page.locator('#session-panel-chat .msg').first.wait_for()
    page.locator('.header-more-btn').click()
    menu = page.locator('#header-session-menu')
    action = menu.get_by_role('menuitem', name='无损接管…', exact=True)
    assert action.is_disabled()
    playwright.expect(action).to_contain_text(reason)
    playwright.expect(menu.get_by_role('menuitem', name='Fork as Codex 转换历史')).to_be_enabled()
    playwright.expect(menu.get_by_role('menuitem', name='Fast fork as Codex 附在首条消息')).to_be_enabled()


def test_details_stay_scrolled_through_header_remeasurement(page):
    button = page.locator('.header-more-btn')
    menu = page.locator('#header-session-menu')
    button.click()
    menu.hover()
    page.mouse.wheel(0, 2000)
    page.wait_for_function('''() => {
        const menu = document.querySelector('#header-session-menu');
        return menu && menu.scrollTop > 0 && menu.scrollHeight - menu.clientHeight - menu.scrollTop < 2;
    }''')
    position = menu.evaluate('item => item.scrollTop')
    page.evaluate('''() => {
        window.dispatchEvent(new Event('resize'));
        return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve())));
    }''')
    assert menu.is_visible() and menu.evaluate('item => item.scrollTop') == position
    page.keyboard.press('Escape')
    assert not menu.is_visible() and button.evaluate('item => item === document.activeElement')
    button.click()
    page.locator('.main-header .title').click()
    assert not menu.is_visible()


def test_canvas_round_trip_retains_both_viewports_and_draft(page):
    chat = page.locator('#session-panel-chat')
    draft = page.get_by_label('Message to agent', exact=True)
    draft.fill('尚未发送')
    chat.evaluate('item => item.scrollTop = 460')
    page.locator('#session-tab-orch').click()
    assert not chat.is_visible()
    page.get_by_role('button', name='＋ 放入当前会话').click()
    page.locator('.orch-node').first.wait_for()
    viewport = page.locator('.orch-canvas-wrap')
    page.wait_for_function('''() => {
        const viewport = document.querySelector('.orch-canvas-wrap');
        const node = viewport.querySelector('.orch-node');
        const centered = node.offsetLeft + (node.offsetWidth - viewport.clientWidth) / 2;
        return Math.abs(viewport.scrollLeft - Math.max(0, centered)) < 1;
    }''')
    viewport.evaluate('item => item.scrollTo(435, 298)')
    page.get_by_role('button', name='委派记录').click()
    page.get_by_role('button', name='自由画布').click()
    page.locator('#session-tab-chat').click()
    assert draft.input_value() == '尚未发送'
    assert chat.evaluate('item => item.scrollTop') == 460
    page.keyboard.press('Alt+c')
    viewport.wait_for()
    assert viewport.evaluate('item => [item.scrollLeft, item.scrollTop]') == [435, 298]
    if page.viewport_size['width'] == 390:
        page.get_by_role('button', name='详情', exact=True).click()
        assert page.locator('#orch-inspector').is_visible()
        page.keyboard.press('Escape')
        assert not page.locator('#orch-inspector').is_visible() and viewport.is_visible()
    page.keyboard.press('Escape')
    assert chat.is_visible() and draft.input_value() == '尚未发送'


def test_canvas_inspector_preserves_edits_and_scroll_on_refresh(page):
    page.locator('#session-tab-orch').click()
    page.get_by_role('button', name='＋ 连接').click()
    inspector = page.locator('#orch-inspector .orch-inspector-body')
    instructions = inspector.locator('textarea').first
    instructions.fill('保留未完成的指令')
    position = inspector.evaluate('''item => {
        item.scrollTop = item.scrollHeight;
        return item.scrollTop;
    }''')
    assert position > 0
    refresh = page.get_by_role('button', name='刷新画布')
    with page.expect_response('**/api/orchestrator/councils'):
        refresh.click()
    playwright.expect(refresh).to_be_enabled()
    assert inspector.is_visible() and inspector.evaluate('item => item.scrollTop') == position
    assert instructions.input_value() == '保留未完成的指令'
    page.get_by_role('button', name='详情', exact=True).click()
    assert not inspector.is_visible()
    link = page.locator('.orch-link-brick').bounding_box()
    assert link['x'] >= 0 and link['x'] + link['width'] <= page.viewport_size['width']
