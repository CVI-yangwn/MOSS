from pathlib import Path


def test_mobile_session_header_actions_are_horizontally_scrollable():
    html = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()
    responsive = html.split("/* ── Responsive ── */", 1)[1]
    mobile_css = responsive.split("@media (max-width: 768px)", 1)[1]
    shell_rule = mobile_css.split(".header-actions-shell {", 1)[1].split("}", 1)[0]

    assert "display: grid" in shell_rule
    assert "grid-template-columns: minmax(0, 1fr) 44px" in shell_rule
    assert "max-width: 100%" in shell_rule
    assert "min-width: 0" in shell_rule
    assert "align-items: center" in shell_rule
    assert "gap: 8px" in shell_rule
    compact_shell_rule = mobile_css.split(".header-actions-shell.is-compact {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns: minmax(0, 1fr) 44px" in compact_shell_rule
    assert "gap: 8px" in compact_shell_rule

    header_rule = mobile_css.split(".header-actions-shell .header-actions {", 1)[1].split("}", 1)[0]
    assert "grid-column: 1" in header_rule
    assert "overflow: visible" in header_rule

    tabs_rule = mobile_css.split(".header-actions-shell .header-actions > .main-tabs {", 1)[1].split("}", 1)[0]
    assert "overflow-x: auto" in tabs_rule
    assert "overflow-y: hidden" in tabs_rule
    assert "-webkit-overflow-scrolling: touch" in tabs_rule
    assert "touch-action: pan-x" in tabs_rule

    more_rule = mobile_css.split(".header-actions-shell .header-more-wrap {", 1)[1].split("}", 1)[0]
    assert "grid-column: 2" in more_rule
    assert "grid-row: 1" in more_rule
    assert "justify-self: end" in more_rule


def test_session_switch_recreates_mobile_header_scroll_container():
    html = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()
    key_marker = ':key="\'session-actions-\' + (selectedSession.sessionId || selectedSession.inTmux || selectedSession.cwd)"'
    key_offset = html.index(key_marker)
    session_header = html[key_offset : key_offset + 3000]

    assert key_marker in session_header
    assert "forkSession(selectedSession)" in session_header
    assert "model-chip" not in session_header
    assert "sessionModel(selectedSession)" not in session_header


def test_mobile_more_menu_is_outside_horizontal_scroller_and_accessible():
    html = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()
    shell = html.split('<div ref="headerActionsShell" class="header-actions-shell"', 1)[1].split('</div>\n      </div>', 1)[0]
    actions_end = shell.index('</div>\n          <div class="header-more-wrap">')
    actions = shell[:actions_end]
    menu = shell[actions_end:]

    assert "header-more-wrap" not in actions
    assert 'aria-haspopup="menu"' in menu
    assert 'role="menu"' in menu
    assert 'role="menuitem"' in menu
    assert '@keydown.escape.stop.prevent="closeHeaderMenu(true)"' in menu
    assert "function closeHeaderMenu(restoreFocus = false)" in html
    assert "Copy session ID" in menu
    assert "toggleRemoteTerminal(); closeHeaderMenu()" in menu
    assert "Remote tmux terminal" in menu


def test_restart_moss_uses_visible_two_click_confirmation():
    html = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()
    menu = html.split('id="header-session-menu"', 1)[1].split('</div>', 1)[0]
    restart_fn = html.split("async function restartMoss()", 1)[1].split("const killArmedKey", 1)[0]
    header_fn = html.split("async function restartMossFromHeader(event)", 1)[1].split("const killArmedKey", 1)[0]

    assert "Confirm restart" in menu
    assert '@click.stop.prevent="restartMossFromHeader($event)"' in menu
    assert ':class="{ armed: mossRestartArmed }"' in menu
    assert "mossRestartArmed.value = true" in restart_fn
    assert "}, 12000);" in restart_fn
    assert "return;" in restart_fn.split("mossRestartArmed.value = true", 1)[1]
    assert "await fetch('/api/system/restart', { method: 'POST' })" in restart_fn
    assert "if (!mossRestartArmed.value)" in header_fn
    assert "armMossRestart()" in header_fn
    assert "event.currentTarget.textContent = 'Confirm restart'" in header_fn
    assert "event.currentTarget.classList.add('armed')" in header_fn
    assert "headerMenuOpen.value = true" in header_fn
    assert "await restartMoss()" in header_fn
    assert "closeHeaderMenu()" in header_fn
    assert "restartMossFromHeader, mossRestarting" in html
    assert ".header-more-menu button.armed" in html
    assert ".btn-ghost.armed" in html


def test_header_actions_compact_from_measured_overflow_and_remeasure_safely():
    html = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()
    base_css = html.split("/* ── Responsive ── */", 1)[0]
    actions_rule = base_css.split(".header-actions {", 1)[1].split("}", 1)[0]

    assert "justify-content: flex-start" in actions_rule
    compact_shell_rule = base_css.split(".header-actions-shell.is-compact {", 1)[1].split("}", 1)[0]
    assert "display: grid" in compact_shell_rule
    assert "grid-template-columns: minmax(0, 1fr) 34px" in compact_shell_rule
    assert ".header-actions-shell.is-compact .compact-menu-action { display: none !important; }" in base_css
    compact_actions_rule = base_css.split(".header-actions-shell.is-compact .header-actions {", 1)[1].split("}", 1)[0]
    assert "grid-column: 1" in compact_actions_rule
    assert "width: 100%" in compact_actions_rule
    assert "min-width: 0" in compact_actions_rule
    compact_tabs_rule = base_css.split(".header-actions-shell.is-compact .header-actions > .main-tabs {", 1)[1].split("}", 1)[0]
    assert "width: 100%" in compact_tabs_rule
    assert "overflow-x: auto" in compact_tabs_rule
    compact_more_rule = base_css.split(".header-actions-shell.is-compact .header-more-wrap {", 1)[1].split("}", 1)[0]
    assert "display: block" in compact_more_rule
    assert "grid-column: 2" in compact_more_rule
    assert "grid-row: 1" in compact_more_rule
    assert '<template v-else>\n      <div ref="mainHeader" class="main-header">' in html
    assert 'ref="headerActionsShell" class="header-actions-shell"' in html
    assert ':class="{ \'is-compact\': headerActionsCompact }"' in html
    assert 'ref="headerActions" class="header-actions"' in html
    assert "const headerActionsCompact = ref(true)" in html
    assert "actions.scrollWidth > actions.clientWidth + 1" in html
    assert "const generation = ++headerMeasureGeneration" in html
    assert "generation !== headerMeasureGeneration" in html
    assert "new ResizeObserver(scheduleHeaderActionsMeasure)" in html
    assert "watch(\n      () => [\n        selectedSession.value?.sessionId" in html
    assert "onBeforeUnmount(() =>" in html
    assert "headerResizeObserver?.disconnect()" in html
    assert "new MutationObserver(scheduleHeaderActionsMeasure)" in html
    assert "headerMutationObserver?.disconnect()" in html


def test_mobile_drawer_can_override_desktop_collapsed_state():
    html = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()
    responsive = html.split("/* ── Responsive ── */", 1)[1]
    mobile = responsive.split("@media (max-width: 768px)", 1)[1]
    desktop_collapsed = responsive.split("@media (min-width: 769px) {", 1)[1]
    tablet = responsive.split("@media (min-width: 769px) and (max-width: 1180px)", 1)[1]

    # The mobile drawer slides with `left`, not `transform`: a transformed
    # ancestor becomes the containing block for position:fixed descendants,
    # which broke the bottom-sheet row menu (it anchored to the off-screen
    # sidebar instead of the viewport). Keep the drawer transform-free.
    open_rule = mobile.split(".sidebar.open {", 1)[1].split("}", 1)[0]
    assert "left: 0" in open_rule
    assert "translateX" not in open_rule
    assert "body.sidebar-collapsed .sidebar" in desktop_collapsed
    assert "pointer-events: none !important" in desktop_collapsed
    tablet_compact_shell_rule = tablet.split(".header-actions-shell.is-compact {", 1)[1].split("}", 1)[0]
    assert "grid-template-columns: minmax(0, 1fr) 44px" in tablet_compact_shell_rule
    assert "min-width: 44px; min-height: 44px" in mobile.split(".mobile-menu-btn {", 2)[2].split("}", 1)[0]
    assert "min-width: 44px" in mobile.split(".header-actions .btn-ghost {", 1)[1].split("}", 1)[0]
    assert "max-height: min(60vh, 420px)" in html
    assert 'class="btn-ghost compact-menu-action" @click="showSearchPanel = true"' in html
    assert '>Search history</button>' in html
