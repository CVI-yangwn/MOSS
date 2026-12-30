"""Sidebar subtraction & group management UI checks."""

from pathlib import Path


REPO_ROOT = Path(__file__).parents[1]
HTML = (REPO_ROOT / "moss" / "static" / "index.html").read_text()
AUTH_PY = (REPO_ROOT / "moss" / "api" / "auth.py").read_text()
OWNERSHIP_PY = (REPO_ROOT / "moss" / "ownership.py").read_text()
WATCHDOG_SH = (REPO_ROOT / "scripts" / "watchdog.sh").read_text()


def test_whiteboard_feature_is_removed():
    assert 'id="session-tab-board"' not in HTML
    assert 'id="session-panel-board"' not in HTML
    assert "/api/board/" not in HTML
    assert "/api/board/" not in AUTH_PY
    assert "def resolve_board(" not in OWNERSHIP_PY
    assert "check_and_restart 8095" not in WATCHDOG_SH
    assert not (REPO_ROOT / "skills" / "excalidraw-canvas").exists()


def test_sidebar_sessions_tab_and_quick_jump_are_removed():
    assert "setSidebarView('sessions')" not in HTML
    assert "setSidebarView('tmux')" in HTML
    assert "setSidebarView('agents')" in HTML
    assert 'class="harness-filter"' not in HTML
    assert 'openSessionJump' not in HTML
    assert 'class="jump-modal"' not in HTML
    assert "e.key === 'k' && (e.ctrlKey || e.metaKey)" not in HTML
    assert "['tmux', 'agents'].includes(storedSidebarView)" in HTML
    assert "['tmux', 'agents'].includes(view)" in HTML


def test_group_archive_and_restore_are_exposed_in_sidebar():
    assert '@click.stop="archiveSessionGroup(entry.group)"' in HTML
    assert '@click.stop="restoreSessionGroup(entry.group)"' in HTML
    assert "/api/auth/session-groups/${encodeURIComponent(group.id)}/archive" in HTML
    assert "/api/auth/session-groups/${encodeURIComponent(group.id)}/restore" in HTML
    entries = HTML.split("const sidebarSessionEntries = computed", 1)[1].split("const bulkSelectableRows", 1)[0]
    assert "(sessionScope.value === 'archive') !== groupArchived" in entries


def test_groups_can_be_reordered_by_drag_or_touch_fallback():
    assert 'class="session-group-drag-handle" draggable="true"' in HTML
    assert '@dragstart.stop="startGroupDrag($event, entry.group)"' in HTML
    assert '@drop.prevent="onGroupContainerDrop(entry.group)"' in HTML
    assert '@click.stop="moveSessionGroup(entry.group, -1)"' in HTML
    assert '@click.stop="moveSessionGroup(entry.group, 1)"' in HTML
    reorder = HTML.split("async function reorderSessionGroup(source, target)", 1)[1].split("function startGroupDrag", 1)[0]
    assert "body: JSON.stringify({ order: to })" in reorder
    assert "sessionGroups.value = data.groups" in reorder
