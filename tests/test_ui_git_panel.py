from urllib.parse import parse_qs, urlsplit

import pytest

from ui_browser import SESSION, browser, page, playwright


@pytest.fixture
def repo(page):
    status = {
        'repo': '/demo', 'repoName': 'demo', 'branch': 'feature/' + 'navigation-' * 8,
        'head': 'abcdef01', 'upstream': 'origin/main', 'ahead': 2, 'behind': 1,
        'staged': [{'path': 'src/main.py', 'status': 'M', 'add': '8', 'del': '1'}],
        'changes': [
            {'path': 'src/main.py', 'status': 'M', 'add': '12', 'del': '4'},
            {'path': 'docs/' + 'long-name-' * 8 + '.md', 'status': 'D', 'add': '0', 'del': '9'},
        ],
        'untracked': [{'path': 'assets/logo.png', 'status': 'U', 'add': '-', 'del': ''}],
        'conflicts': [], 'total': 4,
    }
    posts = []

    def serve(route):
        url = urlsplit(route.request.url)
        action = url.path.split('/fixture/')[1]
        params = parse_qs(url.query)
        if route.request.method == 'POST':
            body = route.request.post_data_json
            posts.append((action, body))
            if action == 'stage':
                for file in status['changes'][:]:
                    if file['path'] in body['paths']:
                        status['changes'].remove(file)
                        status['staged'].append(file)
            return route.fulfill(json={'ok': True, 'head': '12345678'})
        if action == 'status':
            return route.fulfill(json=status)
        if action == 'log':
            commit = {'sha': 'abcdef01', 'short': 'abcdef0', 'ts': 1700000000, 'refs': ['HEAD -> main'], 'parents': [],
                      'subject': '调整布局', 'author': 'Demo'}
            return route.fulfill(json={'commits': [commit], 'hasMore': False})
        if action == 'commit/abcdef01':
            return route.fulfill(json={'message': '调整布局\n\n保留阅读位置', 'files': status['staged']})
        if action == 'diff':
            group = 'commit' if 'commit' in params else 'staged' if 'staged' in params else 'working'
            diff = f'@@ -1,2 +1,2 @@\n-old\n+{group} <em>example</em> ' + 'x' * 160 + '\n context\n'
            return route.fulfill(json={'diff': diff})
        return route.fulfill(status=404)

    page.route('**/api/git/fixture/**', serve)
    page.locator('#session-tab-git').click()
    page.get_by_label('筛选改动文件').wait_for()
    return status, posts


def test_git_scope_filter_and_stage(page, repo):
    status, posts = repo
    panel = page.locator('#git-panel')
    assert panel.evaluate('element => element.scrollWidth <= element.clientWidth')
    assert panel.locator('.git-summary').inner_text().split() == ['+20', '−14']
    page.get_by_label('提交说明', exact=True).fill('保留这个草稿')
    page.get_by_label('筛选改动文件').fill('DOCS/')
    assert page.locator('.git-file').count() == 1
    assert '不受筛选影响' in page.locator('.git-scope').inner_text()
    target = status['changes'][1]['path']
    page.get_by_role('button', name='暂存匹配项', exact=True).click()
    page.get_by_role('button', name='取消暂存匹配项').wait_for()
    assert posts == [('stage', {'paths': [target]})]
    page.get_by_role('button', name='清空筛选').click()
    page.get_by_role('button', name='提交已暂存').click()
    playwright.expect(page.get_by_label('提交说明', exact=True)).to_have_value('')
    assert posts[-1] == ('commit', {'message': '保留这个草稿', 'amend': False, 'stageAll': False})


@pytest.fixture
def worktrees(page, repo):
    status, posts = repo
    trees = [
        {'id': 'base', 'branch': 'main', 'path': '/demo', 'session': True},
        {'id': 'linked', 'branch': 'feature/docs', 'path': '/projects/文档 工作树', 'session': False},
    ]
    status.update(worktrees=trees, worktree='base', branch='main')
    requests = []

    def serve_tree(route):
        url = urlsplit(route.request.url)
        action = url.path.split('/fixture/')[1]
        tree = parse_qs(url.query).get('worktree', ['base'])[0]
        requests.append((action, tree))
        if tree == 'linked' and action == 'status':
            return route.fulfill(json={**status, 'worktree': tree, 'repo': trees[1]['path'],
                                       'repoName': '文档 工作树', 'branch': trees[1]['branch']})
        route.fallback()

    page.route('**/api/git/fixture/**', serve_tree)
    page.get_by_role('button', name='刷新 Git').click()
    picker = page.get_by_label('切换 Git 工作树')
    playwright.expect(picker).to_have_value('base')
    return picker, requests, posts


def test_git_switch_worktrees_scopes_review_graph_actions_and_drafts(page, worktrees):
    picker, requests, posts = worktrees
    draft = page.get_by_label('提交说明', exact=True)
    draft.fill('主工作树草稿')
    page.get_by_role('button', name='查看差异 src/main.py').first.click()
    playwright.expect(page.locator('.git-diff')).to_contain_text('staged')
    requests.clear()
    picker.select_option('linked')
    playwright.expect(page.locator('.git-branch')).to_have_text('feature/docs')
    assert not page.locator('.git-diff').count()
    assert page.locator('.git-worktrees').evaluate('row => row.scrollWidth <= row.clientWidth')
    assert draft.input_value() == ''
    draft.fill('文档草稿')
    page.get_by_role('button', name='提交已暂存').click()
    playwright.expect(draft).to_have_value('')
    assert posts == [('commit', {'message': '文档草稿', 'amend': False, 'stageAll': False})]
    page.get_by_role('button', name='提交历史').click()
    page.get_by_role('button', name='调整布局').click()
    page.locator('.git-commit-files .git-file-open').click()
    playwright.expect(page.locator('.git-diff')).to_contain_text('commit')
    page.get_by_role('button', name='Git Graph').click()
    page.locator('.git-working').wait_for()
    assert {'status', 'commit', 'log', 'commit/abcdef01', 'diff'} <= {action for action, _ in requests}
    assert all(tree == 'linked' for _, tree in requests)
    page.get_by_role('button', name='返回会话目录').click()
    playwright.expect(picker).to_have_value('base')
    page.locator('.git-working').wait_for()
    assert requests[-1] == ('log', 'base')
    page.get_by_role('button', name='工作区 4').click()
    playwright.expect(draft).to_have_value('主工作树草稿')
    picker.select_option('linked')
    playwright.expect(draft).to_have_value('')


def test_git_worktree_discards_slow_status_and_recovers_from_removal(page, worktrees):
    picker, _, posts = worktrees
    pending = []
    page.route('**/api/git/fixture/status?worktree=linked', lambda route: pending.append(route), times=1)
    with page.expect_request('**/api/git/fixture/status?worktree=linked'):
        picker.select_option('linked')
    picker.select_option('base')
    playwright.expect(page.locator('.git-branch')).to_have_text('main')
    with page.expect_response('**/api/git/fixture/status?worktree=linked'):
        pending[0].fulfill(status=409, json={'error': '过期的错误'})
    assert not page.locator('.git-notice').count()
    page.route('**/api/git/fixture/status?worktree=linked', lambda route: route.fulfill(
        status=409, json={'error': '所选工作树已移除'}))
    picker.select_option('linked')
    playwright.expect(page.locator('.git-notice')).to_contain_text('所选工作树已移除')
    assert not page.locator('.git-commit').count()
    page.get_by_role('button', name='返回会话目录').click()
    playwright.expect(page.locator('.git-branch')).to_have_text('main')
    assert not page.locator('.git-notice').count() and not posts


def test_git_filtered_commit_requires_staging(page, repo):
    status, posts = repo
    status['staged'] = []
    status['total'] -= 1
    page.get_by_role('button', name='刷新 Git').click()
    commit = page.get_by_role('button', name='提交已跟踪改动')
    commit.wait_for()
    page.get_by_label('提交说明', exact=True).fill('只提交文档')
    page.get_by_label('筛选改动文件').fill('docs/')
    assert commit.is_disabled()
    page.get_by_label('提交说明', exact=True).press('Control+Enter')
    assert posts == []
    page.get_by_role('button', name='清空筛选').click()
    assert commit.is_enabled()
    page.once('dialog', lambda dialog: dialog.accept())
    commit.click()
    playwright.expect(page.get_by_label('提交说明', exact=True)).to_have_value('')
    assert posts == [('commit', {'message': '只提交文档', 'amend': False, 'stageAll': True})]


def test_git_review_and_history(page, repo):
    page.get_by_label('提交说明', exact=True).fill('未提交草稿')
    if page.viewport_size['width'] > 768:
        page.get_by_role('button', name='全屏审阅').click()
    page.get_by_role('button', name='查看差异 src/main.py').first.click()
    diff = page.locator('.git-diff')
    playwright.expect(diff).to_contain_text('staged <em>example</em>')
    assert not diff.locator('em').count()
    assert diff.evaluate('element => element.scrollWidth <= element.clientWidth')
    assert page.locator('.git-body').is_visible() == (page.viewport_size['width'] > 768)
    page.get_by_role('button', name='下一个文件').click()
    playwright.expect(diff).to_contain_text('working')
    page.get_by_role('button', name='自动换行').click()
    assert diff.evaluate('element => element.scrollWidth > element.clientWidth')
    page.keyboard.press('Escape')
    assert not diff.is_visible()
    page.get_by_role('button', name='提交历史').click()
    page.get_by_role('button', name='调整布局').click()
    page.locator('.git-commit-files .git-file-open').click()
    playwright.expect(diff).to_contain_text('commit')
    assert not page.get_by_role('button', name='暂存此文件').count()
    page.get_by_role('button', name='返回文件列表').click()
    playwright.expect(page.locator('.git-commit-files .git-file-open')).to_be_focused()
    page.get_by_role('button', name='工作区 4').click()
    assert page.get_by_label('提交说明', exact=True).input_value() == '未提交草稿'


def test_git_conflicts_and_discard_confirmation(page, repo):
    status, posts = repo
    amend = page.get_by_role('checkbox', name='修改上次提交')
    amend.check()
    status['head'] = '12345678'
    status['conflicts'] = [{'path': 'merge.txt', 'status': '!'}]
    status['total'] += 1
    page.get_by_role('button', name='刷新 Git').click()
    page.get_by_text('merge.txt', exact=True).wait_for()
    assert not amend.is_checked()
    page.get_by_label('提交说明', exact=True).fill('不可提交')
    assert page.get_by_role('button', name='提交已暂存').is_disabled()
    dialogs = []

    def dismiss(dialog):
        dialogs.append(dialog.message)
        dialog.dismiss()

    page.on('dialog', dismiss)
    page.get_by_role('button', name='放弃改动 assets/logo.png').click()
    assert dialogs and '无法恢复' in dialogs[0]
    assert posts == []


def test_git_read_only_session_can_review_without_write_controls(page, repo):
    status, posts = repo
    read_only = {**SESSION, 'sharedWithMe': True, 'accessLevel': 'read', 'ownerUserId': 'user:other'}

    def serve_session(route):
        path = urlsplit(route.request.url).path
        if path == '/api/agent/sessions':
            return route.fulfill(json=[read_only])
        if path == '/api/agent/sessions/fixture':
            return route.fulfill(json=read_only)
        route.fallback()

    page.route('**/api/agent/sessions**', serve_session)
    page.reload()
    page.locator('#app:not([inert])').wait_for()
    page.locator('#session-tab-git').click()
    page.get_by_text('只读会话 · 仅可查看改动').wait_for()
    assert page.locator('.git-file').count() == status['total']
    assert not page.locator('.git-stage, .git-commit, .git-bulk, .git-danger').count()
    page.get_by_role('button', name='查看差异 src/main.py').first.click()
    playwright.expect(page.locator('.git-diff')).to_contain_text('staged')
    assert not page.locator('.git-diff-tools .git-bulk').count()
    assert posts == []


def test_git_responsive_review_and_escape(page, repo):
    panel = page.locator('#git-panel')
    chat = page.locator('main.main')
    if page.viewport_size['width'] > 768:
        assert page.locator('.git-review-hint').is_visible()
        page.set_viewport_size({'width': 1280, 'height': 720})
        assert chat.bounding_box()['width'] >= 420
        assert page.locator('.main-header .title').bounding_box()['width'] > 32
        assert page.locator('.main-tabs').evaluate('element => element.scrollWidth <= element.clientWidth')
        assert not page.locator('.git-review-hint').is_visible()
        page.set_viewport_size({'width': 960, 'height': 720})
    playwright.expect(panel).to_have_attribute('aria-modal', 'true')
    assert chat.evaluate('element => element.inert')
    assert panel.bounding_box()['width'] == page.viewport_size['width']
    page.get_by_role('button', name='查看差异 src/main.py').first.click()
    page.locator('.git-diff').wait_for()
    page.evaluate('document.activeElement.blur()')
    page.keyboard.press('Escape')
    assert not page.locator('.git-diff').count() and panel.is_visible()
    page.keyboard.press('Escape')
    assert not panel.is_visible() and not chat.evaluate('element => element.inert')
    playwright.expect(page.locator('#session-tab-git')).to_be_focused()


def test_git_commit_failure_preserves_draft_for_retry(page, repo):
    if page.viewport_size['width'] > 768:
        page.get_by_role('button', name='全屏审阅').click()
    page.route('**/api/git/fixture/commit', lambda route: route.fulfill(status=409, json={'error': '提交未完成'}), times=1)
    message = page.get_by_label('提交说明', exact=True)
    button = page.get_by_role('button', name='提交已暂存')
    alert = page.locator('#git-panel [role="alert"]')
    draft = '允许重试的提交'
    disabled_background = button.evaluate('element => getComputedStyle(element).background')
    message.fill(draft)
    page.wait_for_function(
        'background => getComputedStyle(document.querySelector(".git-primary")).background !== background',
        arg=disabled_background,
    )
    button.click()
    playwright.expect(alert).to_contain_text('提交未完成')
    assert message.input_value() == draft
    button.click()
    playwright.expect(message).to_have_value('')
    assert not alert.is_visible()


def test_git_graph_topology_and_review(page, repo):
    _, posts = repo
    requests = []
    branches = ['refs/heads/main', 'refs/heads/feature/docs', 'refs/remotes/origin/main']
    history = [
        ('abcdef01', '合入文档', ['11111111', '22222222'], ['HEAD -> main', 'origin/main']),
        ('22222222', '更新文档', ['33333333'], ['feature/docs', 'tag: v1']),
        ('11111111', '调整导航', ['33333333'], []),
        ('33333333', '初始化', [], []),
    ]
    commits = [dict(sha=sha, short=sha[:7], subject=subject, parents=parents, refs=refs, ts=1700000000, author='Demo')
               for sha, subject, parents, refs in history]

    def serve_log(route):
        params = parse_qs(urlsplit(route.request.url).query)
        scope = params.get('scope', [''])[0]
        skip = int(params['skip'][0])
        requests.append((scope, skip))
        if not scope:
            return route.fallback()
        selected = [commits[1], commits[-1]] if scope == branches[1] else commits
        return route.fulfill(json={'commits': selected[skip:skip + 2], 'branches': branches, 'hasMore': skip + 2 < len(selected)})

    page.route('**/api/git/fixture/log?*', serve_log)
    page.get_by_role('button', name='Git Graph').click()
    graph = page.get_by_label('分支提交图')
    rows = graph.locator('.git-entry')
    playwright.expect(rows).to_have_count(2)
    assert requests == [('all', 0)]
    assert graph.bounding_box()['width'] == page.viewport_size['width']
    assert graph.locator('.git-refs .is-head').inner_text() == 'HEAD → main'
    assert graph.locator('.git-refs .is-tag').inner_text() == 'v1'
    assert graph.locator('.git-history').evaluate('element => element.scrollWidth <= element.clientWidth')
    lanes = graph.locator('.git-lanes svg')
    playwright.expect(lanes).to_have_count(1)
    nodes = lanes.locator('circle')
    playwright.expect(nodes).to_have_count(3)
    assert lanes.locator('circle.current').count() == 1
    assert nodes.nth(1).get_attribute('cx') != nodes.nth(2).get_attribute('cx')
    assert lanes.locator('path.line[d*="C"]').count() == 1
    assert rows.nth(1).evaluate("row => row.style.getPropertyValue('--ref-color')") == nodes.nth(2).get_attribute('fill')
    position = rows.nth(1).bounding_box()
    assert position['height'] == (38 if page.viewport_size['width'] == 390 else 24)
    if page.viewport_size['width'] > 768:
        for column in ('date', 'author', 'sha'):
            heading = graph.locator('.git-graph-columns .graph-' + column)
            assert heading.bounding_box()['x'] == rows.first.locator('.graph-' + column).bounding_box()['x']
    node = nodes.nth(1).bounding_box()
    page.mouse.click(node['x'] + node['width'] / 2, node['y'] + node['height'] / 2)
    playwright.expect(graph.get_by_text('与第一父提交对比')).to_be_visible()
    assert rows.nth(1).bounding_box() == position
    history_box = graph.locator('.git-history').bounding_box()
    assert graph.locator('.git-graph-details').bounding_box()['y'] >= history_box['y'] + history_box['height'] - 1
    assert graph.get_by_role('button', name='11111111').is_disabled()
    graph.get_by_role('button', name='加载更多提交').click()
    playwright.expect(rows).to_have_count(4)
    assert requests[-1] == ('all', 2)
    playwright.expect(nodes).to_have_count(5)
    assert lanes.locator('path.line[d*="C"]').get_attribute('d').count('C') == 2
    assert graph.evaluate('''panel => {
        const centers = selector => Array.from(panel.querySelectorAll(selector), element => {
            const box = element.getBoundingClientRect();
            return box.top + box.height / 2;
        });
        const rows = centers('[data-commit]');
        return centers('.git-lanes circle').every((center, index) => Math.abs(center - rows[index]) < 0.5);
    }''')
    page.get_by_role('button', name='定位分叉').click()
    playwright.expect(rows.first.locator('.git-log-open')).to_be_focused()
    page.get_by_role('button', name='定位分叉').click()
    playwright.expect(rows.last.locator('.git-log-open')).to_be_focused()
    page.get_by_role('button', name='定位 HEAD').click()
    playwright.expect(rows.first.locator('.git-log-open')).to_be_focused()
    graph.get_by_role('button', name='11111111').click()
    playwright.expect(rows.nth(2).locator('.git-log-open')).to_be_focused()
    search = page.get_by_label('查找已加载的提交')
    search.fill('文档')
    playwright.expect(rows.first).to_have_class('git-entry active is-match')
    search.press('Enter')
    playwright.expect(rows.nth(1)).to_have_class('git-entry is-match')
    assert rows.count() == 4
    search.press('Escape')
    assert not search.input_value()
    graph.locator('.git-commit-files .git-file-open').click()
    playwright.expect(page.locator('.git-diff')).to_contain_text('commit')
    assert not page.locator('.git-diff-tools .git-bulk').count()
    page.get_by_role('button', name='返回文件列表').click()
    page.get_by_label('提交图分支范围').select_option(branches[1])
    playwright.expect(rows).to_have_count(2)
    assert requests[-1] == (branches[1], 0)
    assert not graph.locator('.git-commit-files').count()
    playwright.expect(nodes).to_have_count(2)
    assert lanes.locator('path.line[d*="C"]').count() == 0
    page.get_by_role('button', name='提交历史').click()
    page.get_by_role('button', name='调整布局').wait_for()
    assert requests[-1] == ('', 0) and not page.locator('.git-lanes').count()
    if page.viewport_size['width'] > 768:
        assert page.locator('#git-panel').bounding_box()['width'] < page.viewport_size['width']
    assert not posts


def test_git_graph_without_parent_data_prompts_for_server_update(page, repo):
    page.route('**/api/git/fixture/log?*', lambda route: route.fulfill(json={
        'commits': [{'sha': 'abcdef01', 'refs': [], 'subject': '旧服务'}], 'hasMore': False,
    }), times=1)
    page.get_by_role('button', name='Git Graph').click()
    graph = page.get_by_label('分支提交图')
    playwright.expect(graph.get_by_role('alert')).to_contain_text('父提交信息')
    assert not graph.locator('.git-lanes').count()
    graph.get_by_role('button', name='重试').click()
    playwright.expect(graph.locator('.git-lanes circle')).to_have_count(2)


def test_graph_toolbar_and_working_tree(page, repo):
    page.get_by_role('button', name='Git Graph').click()
    page.locator('.git-working').wait_for()
    width = 640 if page.viewport_size['width'] > 768 else 320
    page.set_viewport_size({'width': width, 'height': 720})
    scope = page.get_by_label('提交图分支范围')
    assert scope.bounding_box()['width'] >= 96
    assert page.locator('.git-graph-bar').evaluate('bar => bar.scrollWidth <= bar.clientWidth')
    with page.expect_request('**/api/git/fixture/log?*remotes=false&scope=all') as request:
        page.get_by_role('checkbox', name='显示远程分支').uncheck()
    assert parse_qs(urlsplit(request.value.url).query)['limit'] == ['100']
    page.locator('.git-working .git-log-open').click()
    playwright.expect(page.get_by_label('筛选改动文件')).to_be_visible()


def test_git_graph_discards_stale_branch_and_overlapping_pages(page, repo):
    pending = []
    requests = []
    commit = dict(sha='aabbccdd', short='aabbccd', parents=[], refs=[], subject='第一版', author='Demo', ts=1700000000)
    updated = dict(commit, sha='123abcde', short='123abcd', parents=[commit['sha']], subject='新版本')

    def serve_log(route):
        params = parse_qs(urlsplit(route.request.url).query)
        scope = params['scope'][0]
        requests.append((scope, int(params['skip'][0])))
        if scope == 'HEAD':
            pending.append(route)
            return
        if len(requests) <= 3:
            return route.fulfill(json={'commits': [commit], 'branches': [], 'hasMore': True})
        route.fulfill(json={'commits': [updated, commit], 'branches': [], 'hasMore': False})

    page.route('**/api/git/fixture/log?*', serve_log)
    page.get_by_role('button', name='Git Graph').click()
    graph = page.get_by_label('分支提交图')
    graph.get_by_text('第一版', exact=True).wait_for()
    with page.expect_response('**/api/git/fixture/log?*skip=0&scope=all'):
        graph.get_by_role('button', name='加载更多提交').click()
    playwright.expect(graph).to_have_attribute('aria-busy', 'false')
    playwright.expect(graph.locator('.git-entry')).to_have_count(1)
    with page.expect_request('**/api/git/fixture/log?*scope=HEAD'):
        page.get_by_label('提交图分支范围').select_option('HEAD')
    page.get_by_label('提交图分支范围').select_option('all')
    graph.get_by_text('新版本', exact=True).wait_for()
    assert requests == [('all', 0), ('all', 1), ('all', 0), ('HEAD', 0), ('all', 0)]
    with page.expect_response('**/api/git/fixture/log?*scope=HEAD'):
        pending[0].fulfill(json={'commits': [], 'hasMore': False, 'branches': []})
    playwright.expect(graph.locator('.git-entry')).to_have_count(2)
    assert graph.get_by_text('新版本', exact=True).is_visible()
