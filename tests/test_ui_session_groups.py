"""Sidebar markup and wiring for manual session groups.

The feature is drag-and-drop in a Vue template, so these assert on the shipped
markup: the group container, its drop handlers, draggable rows, the touch
fallback in the row menu, and that manual groups take precedence over the
automatic fork grouping in sidebarSessionEntries.
"""

from pathlib import Path


HTML = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()


def _fn(name: str) -> str:
    """Body of a top-level function declaration, up to the next declaration."""
    body = HTML.split(f"function {name}(", 1)[1]
    return body.split("\n    function ", 1)[0]


def test_new_group_toolbar_is_rendered_with_a_create_action():
    toolbar = HTML.split('class="session-group-toolbar"', 1)[1].split("</div>", 1)[0]

    assert 'createSessionGroup' in toolbar
    assert "New group" in toolbar


def test_group_container_accepts_drops_and_shows_drop_state():
    group = HTML.split('class="session-group"', 1)[1].split("</div>", 1)[0]

    assert "onGroupContainerDragOver(entry.group.id)" in group
    assert "onGroupContainerDrop(entry.group)" in group
    assert "groupDropTarget === entry.group.id" in group
    # dragover must be prevented or the browser rejects the drop outright.
    assert "@dragover.prevent" in group


def test_toolbar_is_the_ungroup_drop_target():
    toolbar = HTML.split('class="session-group-toolbar"', 1)[1].split("</div>", 1)[0]

    assert "onUngroupedDrop" in toolbar
    assert "onGroupDragOver('ungrouped')" in toolbar
    assert "Drop here to ungroup" in toolbar


def test_session_rows_are_draggable_with_start_and_end_handlers():
    row = HTML.split('v-else class="session-item"', 1)[1].split(">", 1)[0]

    assert ':draggable="!sharedViewMode"' in row
    assert "startSessionDrag($event, entry.session)" in row
    assert "@dragend=\"endSessionDrag\"" in row
    assert "dragging: isSessionDragging(entry.session)" in row


def test_row_menu_offers_group_actions_for_touch():
    """HTML5 drag events never fire on touch, so grouping needs a menu path."""
    assert "sessionGroupMenuTargets(entry.session)" in HTML
    assert "addSessionToGroup(g, entry.session)" in HTML
    assert "removeSessionFromGroups(entry.session)" in HTML


def test_group_header_exposes_rename_and_delete_with_labels():
    header = HTML.split('class="session-group-header"', 1)[1].split("</div>\n          </div>", 1)[0]

    assert "startRenameSessionGroup(entry.group)" in header
    assert "deleteSessionGroup(entry.group)" in header
    assert "'Rename group ' + entry.group.name" in header
    assert "'Delete group ' + entry.group.name" in header
    assert ':aria-expanded="entry.expanded"' in header


def test_group_toggle_is_a_button_with_expand_collapse_label():
    header = HTML.split('class="session-group-header"', 1)[1].split("</div>\n          </div>", 1)[0]

    assert "toggleSessionGroup(entry.group)" in header
    assert "(entry.expanded ? 'Collapse ' : 'Expand ')" in header


def test_manual_groups_take_precedence_over_fork_grouping():
    entries = HTML.split("const sidebarSessionEntries = computed", 1)[1].split("const bulkSelectableRows", 1)[0]

    # Grouped keys are removed before fork grouping runs, so no row renders twice.
    assert "sessionGroupKeys(session).forEach(key => groupedKeys.add(key))" in entries
    assert "rows.filter(session => !sessionGroupKeys(session).some(key => groupedKeys.has(key)))" in entries
    assert entries.index("kind: 'manualGroup'") < entries.index("buildForkGroups(ungrouped)")


def test_codex_group_membership_survives_tmux_key_upgrade_to_rollout_uuid():
    """Codex discovery upgrades a live row from tmux:<pane> to a UUID.

    The group may have persisted the earlier tmux key, so both resolution and
    duplicate suppression must compare every identity alias for the row.
    """
    aliases = _fn("sessionGroupKeys")
    entries = HTML.split("const sidebarSessionEntries = computed", 1)[1].split("const bulkSelectableRows", 1)[0]

    assert "`${node || 'local'}:${harness}:tmux:${clean}`" in aliases
    assert "`local:${harness}:${id}`" in aliases
    assert "sessionGroupKeys(row).forEach" in entries
    assert "sessionGroupKeys(session).some(key => groupedKeys.has(key))" in entries


def test_group_deduplicates_legacy_tmux_and_rollout_keys_for_one_codex_session():
    entries = HTML.split("const sidebarSessionEntries = computed", 1)[1].split("const bulkSelectableRows", 1)[0]

    assert "const memberIdentities = new Set()" in entries
    assert "const identity = sessionPinKey(session) || sessionKey(session)" in entries
    assert "memberIdentities.has(identity)" in entries


def test_search_expands_groups_and_hides_empty_ones():
    entries = HTML.split("const sidebarSessionEntries = computed", 1)[1].split("const bulkSelectableRows", 1)[0]

    assert "const searching = searchQuery.value.trim().length > 0" in entries
    assert "if (searching && !members.length) return" in entries
    assert "const expanded = searching || !group.collapsed" in entries


def test_groups_load_on_mount_and_on_user_switch():
    mounted = HTML.split("onMounted(async () =>", 1)[1].split("setInterval(loadSessions", 1)[0]
    switch = _fn("confirmUserSwitch")

    assert "loadSessionGroups()" in mounted
    assert "loadSessionGroups()" in switch


def test_group_handlers_are_exposed_to_the_template():
    returned = HTML.split("archivedSessions, sessionScope, setSessionScope", 1)[1][:1200]

    for name in (
        "sessionGroups",
        "createSessionGroup",
        "deleteSessionGroup",
        "addSessionToGroup",
        "removeSessionFromGroups",
        "sessionGroupOf",
        "sessionGroupMenuTargets",
        "startSessionDrag",
        "onGroupDrop",
        "onUngroupedDrop",
    ):
        assert name in returned, name


def test_membership_uses_the_pin_key_so_it_survives_restarts():
    body = _fn("sessionGroupOf")
    assert "new Set(sessionGroupKeys(item))" in body
    assert "(group.members || []).some(key => keys.has(key))" in body


def test_ungroup_uses_the_wildcard_group_route():
    body = _fn("removeSessionFromGroups")
    assert "/api/auth/session-groups/-/members/" in body
    assert "encodeURIComponent(key)" in body


def test_delete_confirm_states_that_sessions_are_kept():
    body = _fn("deleteSessionGroup")
    assert "confirm(" in body
    assert "Sessions are not killed" in body


def test_group_accent_rail_and_drop_highlight_are_styled():
    assert ".session-group {" in HTML
    assert "--group-color" in HTML
    assert ".session-group.drop-target {" in HTML
    assert ".session-item.dragging {" in HTML


def test_group_color_is_applied_to_header_and_member_rows():
    """A 3px rail alone is easy to miss; the colour has to read across the block.

    Member rows live outside the .session-group element in the flat entry list,
    so they need the colour passed down via an inline custom property.
    """
    header = HTML.split(".session-group-header {", 1)[1].split("}", 1)[0]
    assert "var(--group-color" in header

    member = HTML.split(".session-item.in-group {", 1)[1].split("}", 1)[0]
    assert "var(--group-color" in member

    row_style = _fn("sessionRowStyle")
    assert "'--group-color'" in row_style
    assert "entry.groupColor" in row_style

    entries = HTML.split("const sidebarSessionEntries = computed", 1)[1].split("const bulkSelectableRows", 1)[0]
    assert "groupColor: group.color" in entries


def test_group_color_can_be_changed_from_the_header():
    swatch = HTML.split('class="session-group-swatch"', 1)[1].split(">", 1)[0]
    assert 'type="color"' in swatch
    assert "recolorSessionGroup(entry.group, $event.target.value)" in swatch
    assert "aria-label" in swatch

    recolor = _fn("recolorSessionGroup")
    # Only hex literals may reach the server, matching the backend validation.
    assert "#(?:[0-9a-f]{3}|[0-9a-f]{6})" in recolor
    assert "patchSessionGroup(group, { color: value })" in recolor


def test_group_header_reports_members_hidden_by_the_harness_filter():
    """Groups span harnesses but the sidebar shows one at a time.

    Without the total, a pi-only group looks mysteriously empty while the claude
    tab is selected.
    """
    entries = HTML.split("const sidebarSessionEntries = computed", 1)[1].split("const bulkSelectableRows", 1)[0]
    assert "totalCount: (group.members || []).length" in entries

    header = HTML.split('class="session-group-count"', 1)[1].split("</span>", 1)[0]
    assert "entry.totalCount > entry.memberCount" in header

    empty = HTML.split('class="session-group-empty"', 1)[1].split("</div>", 1)[0]
    assert "hidden by the current harness or filter" in empty


def test_touch_layout_keeps_group_actions_visible():
    """Hover-reveal actions are unreachable on touch.

    267bc55 moved group actions into a ⋯ disclosure menu whose summary is always
    rendered; inside the menu the actions are opaque rather than hover-revealed.
    """
    menu_actions = HTML.split(".session-group-menu .session-group-actions {", 1)[1].split("}", 1)[0]
    assert "opacity: 1" in menu_actions
    assert '<details class="session-group-menu"' in HTML
    media = HTML.split("@media (max-width: 768px)", 1)[1]
    assert ".session-group-header { min-height: 44px; }" in media
    assert ".session-group-menu > summary { width: 40px; height: 40px; }" in media
