from pathlib import Path


HTML = (Path(__file__).parents[1] / "moss" / "static" / "index.html").read_text()


def _rule(source: str, selector: str) -> str:
    return source.split(selector + " {", 1)[1].split("}", 1)[0]


def test_mid_width_header_stacks_before_actions_clip():
    assert ".main-header {\n  min-height: 62px;\n  flex-shrink: 0;" in HTML
    media = HTML.split("@media (min-width: 769px) and (max-width: 1180px)", 1)[1]

    assert "flex-direction: column" in _rule(media, ".main-header")
    actions = _rule(media, ".header-actions")
    assert "overflow-y: hidden" in actions
    assert "min-height: 38px" in actions
    assert "flex: 1 1 auto" in actions
    assert "flex: 0 0 auto" in _rule(media, ".main-header > :first-child")
    assert "width: 100%" in _rule(media, ".header-actions-shell")
    assert "display: none !important" in _rule(media, ".header-actions .compact-menu-action")


def test_desktop_header_uses_runtime_overflow_instead_of_a_wider_fixed_breakpoint():
    base = HTML.split("/* ── Responsive ── */", 1)[0]
    actions = _rule(base, ".header-actions")

    assert "justify-content: flex-start" in actions
    assert "overflow-x: auto" in actions
    assert "window.matchMedia('(max-width: 1180px)').matches" in HTML
    assert "actions.scrollWidth > actions.clientWidth + 1" in HTML
    assert "headerActionsCompact.value = false" in HTML
    assert "await nextTick()" in HTML
    assert "headerMutationObserver.observe(mainHeader.value" in HTML


def test_deep_link_overrides_cached_selection_until_user_interacts():
    assert "const sidebarTab = ref(deepLinkHarness ? _validAgent(deepLinkHarness) : preferredAgent.value)" in HTML
    assert "if (selectionEpoch === requestSelectionEpoch && !deepLinkConsumed && deepLinkSessionId)" in HTML
    assert "selectionEpoch === requestSelectionEpoch && !selectedSession.value && !deepLinkConsumed" not in HTML


def test_kill_confirmation_survives_computed_sidebar_row_recreation():
    assert "const killArmedKey = ref('')" in HTML
    assert "return Boolean(key && killArmedKey.value === key)" in HTML
    assert "entry.session._armed" not in HTML
    assert "`/api/agent/sessions/${encodedSessionId(localSessionId)}?harness=${encodedHarness(agentSession)}`" in HTML
    assert "if (!resp.ok || !data.success)" in HTML


def test_mobile_drawer_leaves_overlay_dismiss_area_and_uses_touch_targets():
    responsive = HTML.split("/* ── Responsive ── */", 1)[1]
    mobile = responsive.split("@media (max-width: 768px)", 1)[1]
    sidebar = _rule(mobile, ".sidebar")
    session_action = _rule(mobile, ".btn-session-action, .session-action-menu > summary")

    assert "width: min(86vw, 320px)" in sidebar
    assert "min-width: min(86vw, 320px)" in sidebar
    assert "min-width: 44px" in session_action
    assert "height: 44px" in session_action
    assert "min-width: 44px" in _rule(mobile, ".sidebar-reopen-btn, .msg-copy-btn, .quick-chip, .btn-attach")
    assert "min-height: 44px" in _rule(mobile, ".fork-group-header")
    assert ":root { --sidebar-w: 100vw; }" not in mobile


def test_desktop_collapsed_sidebar_control_does_not_cover_session_title():
    desktop = HTML.split("@media (min-width: 769px)", 1)[1]
    header = _rule(desktop, "body.sidebar-collapsed .main-header,\n  #app.sidebar-collapsed .main-header")

    assert "padding-left: 58px" in header


def test_chat_feed_contains_long_tokens_and_composer_respects_safe_area():
    chat = HTML.split("/* ── Chat ── */", 1)[1]
    messages = _rule(chat, ".chat-messages")
    body = _rule(chat, ".msg-body")
    responsive = HTML.split("/* ── Responsive ── */", 1)[1]
    mobile = responsive.split("@media (max-width: 768px)", 1)[1]

    assert "overflow-x: hidden" in messages
    assert "overflow-wrap: anywhere" in body
    assert "env(safe-area-inset-bottom)" in _rule(mobile, ".chat-input")


def test_chat_paste_only_intercepts_real_files_not_plain_text():
    paste = HTML.split("function handlePaste(e)", 1)[1].split("\n    }", 1)[0]

    assert "const blob = item.getAsFile?.();" in paste
    assert "if (blob && isSupportedPasteFile(item, blob))" in paste
    assert paste.index("const blob = item.getAsFile?.();") < paste.index("e.preventDefault();")
    assert "if (!file) return false;" in HTML.split("function isSupportedPasteFile", 1)[1].split("\n    }", 1)[0]


def test_session_rows_and_disclosures_expose_keyboard_semantics():
    assert 'class="session-item"' in HTML
    assert 'role="button" tabindex="0"' in HTML
    assert '@keydown.enter="jumpToClaudeSession(entry.session); showSidebar = false"' in HTML
    assert 'class="session-action-menu"' in HTML
    assert "{{ isKillArmed(entry.session) ? 'Confirm kill' : 'Kill session' }}" in HTML
    assert 'class="thinking-block"' in HTML and ':aria-expanded="!!part._expanded"' in HTML
    assert '<button class="tool-header"' in HTML


def test_primary_navigation_has_tab_semantics_without_duplicate_pin_bar():
    assert 'class="main-tabs" role="tablist"' in HTML
    assert 'class="pinned-tabs"' not in HTML
    assert 'class="pin-tab"' not in HTML
    assert 'aria-controls="session-panel-chat"' in HTML
    assert ':tabindex="!orchOpen && mainTab === \'chat\' ? 0 : -1"' in HTML
    assert ':aria-selected="!orchOpen && mainTab === \'chat\'"' in HTML
    assert ':tabindex="orchOpen ? 0 : -1" :aria-selected="orchOpen"' in HTML
    assert 'aria-controls="session-panel-orch"' in HTML
    assert 'id="session-panel-orch" class="orch-fs" role="tabpanel" aria-label="画布"' in HTML
    assert 'role="tabpanel" aria-labelledby="session-tab-chat"' in HTML
    assert '@keydown.left.prevent="moveMainTabFocus(-1)"' in HTML


def test_ctrl_shortcuts_have_accessible_names():
    # The composer model picker (and its label/focus handling) was removed in
    # cdba61e/2c158c6; the Ctrl quick-keys are the remaining composer controls.
    assert 'aria-label="Send Ctrl+C to interrupt"' in HTML
    assert 'aria-label="Send Ctrl+B twice (run current turn in background)"' in HTML


def test_legacy_notification_bar_removed_cleanly():
    assert 'class="msg-manager"' not in HTML
    assert "notificationBarVisible" not in HTML
    assert "pollGlobalTtsCompletions" not in HTML
    assert "msgMgr" not in HTML


def test_eye_care_themes_include_every_supplied_rgb_and_persist_safely():
    expected = {
        "eye-mung-bean": ("绿豆沙", "#c7edcc"),
        "eye-galaxy-white": ("银河白", "#ffffff"),
        "eye-almond": ("杏仁黄", "#faf9de"),
        "eye-autumn": ("秋叶褐", "#fff2e2"),
        "eye-rouge": ("胭脂红", "#fde6e0"),
        "eye-sea-sky": ("海天蓝", "#dce2f1"),
        "eye-kudzu": ("葛巾紫", "#e9ebfe"),
        "eye-aurora-gray": ("极光灰", "#eaeaef"),
        "eye-grass": ("青草绿", "#e3edcd"),
        "eye-pc-manager": ("电脑管家", "#cce8cf"),
        "eye-wps": ("WPS", "#6e7b6c"),
    }

    for theme_id, (name, color) in expected.items():
        assert f'[data-theme="{theme_id}"]' in HTML
        assert f"id: '{theme_id}', name: '{name}'" in HTML
        assert color in HTML

    assert "const validThemeIds = new Set(THEMES.map(theme => theme.id))" in HTML
    assert "validThemeIds.has(storedTheme) ? storedTheme : 'default'" in HTML
    assert "_lsSet(_LS_THEME, themeId)" in HTML
    assert 'class="theme-card"' in HTML
    assert ':aria-pressed="currentTheme === t.id"' in HTML


def test_session_refresh_never_retargets_selection_by_shared_cwd():
    same_target = HTML.split("function sameLiveSessionTarget(a, b)", 1)[1].split("\n    }", 1)[0]
    reconciliation = HTML.split("if (previous && requestSelectedKey)", 1)[1].split("} catch(e)", 1)[0]

    assert "a.tmuxPaneId === b.tmuxPaneId" in same_target
    assert "a.tmuxWindowId === b.tmuxWindowId" in same_target
    assert "a.cwd" not in same_target
    assert "data.find(s => sameLiveSessionTarget(previous, s))" in reconciliation
    assert "selectedSession.value = { ...previous, ...replacement }" in reconciliation


def test_slow_harness_history_polling_survives_slow_replies_and_session_refreshes():
    assert "const SLOW_HARNESS_FAST_POLL_MS = 120000" in HTML
    assert "((targetKind === 'agy' || targetKind === 'hermes') ? SLOW_HARNESS_FAST_POLL_MS : DEFAULT_FAST_POLL_MS)" in HTML

    poll = HTML.split("async function pollNewMessages(force = false)", 1)[1].split("async function pollWaitingState", 1)[0]
    assert "if (loadingHistory.value)" in poll
    assert poll.index("if (loadingHistory.value)") < poll.index("lastHistoryPollAt = now")
    assert "if (!force && now - lastHistoryPollAt < interval) return" in poll
    assert "if (force) pendingHistoryPollKey = targetKey" in poll
    assert "requestHistoryPoll(0, true, pendingKey)" in poll

    reconciliation = HTML.split("if (previous && requestSelectedKey)", 1)[1].split("} catch(e)", 1)[0]
    assert "const previousCount = Number(previous.messageCount || 0)" in reconciliation
    assert "nextCount > previousCount || (nextActivity && nextActivity !== previousActivity)" in reconciliation
    assert "requestHistoryPoll(0, true, requestSelectedKey)" in reconciliation

    alert_ev = HTML.split("function _alertEvent(ev)", 1)[1].split("async function pollAlertEvents", 1)[0]
    assert "ev.type === 'session.completed' && selectedSession.value && sameSession(sess, selectedSession.value)" in alert_ev
    assert "requestHistoryPoll(0, true, sessionKey(selectedSession.value))" in alert_ev


def test_pi_history_cache_is_scoped_to_rollout_identity():
    assert "function sessionHistoryKey(s)" in HTML
    assert "function canRestoreMessageCache(s)" in HTML
    history_key = HTML.split("function sessionHistoryKey(s)", 1)[1].split("\n    }", 1)[0]
    assert "s?.jsonlPath" in history_key
    assert "s?.sessionFile" in history_key
    assert "isPiHarness(sessionKind(s)) && s?.created" in history_key
    restore_cache = HTML.split("function canRestoreMessageCache(s)", 1)[1].split("\n    }", 1)[0]
    # Any tmux placeholder (not just pi) refuses to restore a cached transcript.
    assert "return Boolean(sid && !sid.startsWith('tmux:'))" in restore_cache

    # Transcript caches are not restored before /api/auth/me establishes the
    # owner (7e87620), so startup never shows a previous login's conversation.
    initial_cache = HTML.split("const cachedSessions =", 1)[1].split("const sessions = ref", 1)[0]
    assert "const cachedSelectedHistoryKey = '';" in initial_cache
    assert "const cachedMessages = [];" in initial_cache
    assert "_lsGet(" not in initial_cache

    refresh = HTML.split("if (previous && requestSelectedKey)", 1)[1].split("} catch(e)", 1)[0]
    assert "const previousHistoryKey = sessionHistoryKey(previous)" in refresh
    assert "const nextHistoryKey = sessionHistoryKey(selectedSession.value)" in refresh
    assert "nextHistoryKey !== previousHistoryKey" in refresh
    assert "historyCache.delete(previousHistoryKey)" in refresh

    poll = HTML.split("async function pollNewMessages(force = false)", 1)[1].split("async function pollWaitingState", 1)[0]
    assert "const targetHistoryKey = sessionHistoryKey(selectedSession.value)" in poll
    assert "const baseMessages = chatMessagesKey === targetHistoryKey ? chatMessages.value : []" in poll


def test_slow_collaboration_snapshot_does_not_block_initial_session_list():
    mounted = HTML.split("onMounted(async () =>", 1)[1].split("setInterval(loadSessions", 1)[0]

    # The point is what is awaited up front vs deferred, not the exact member
    # list — cheap per-user lookups get added here over time.
    assert "const initialLoads = [loadSessions(), loadSessionPins()" in mounted
    assert mounted.index("await Promise.all(initialLoads)") < mounted.rindex("loadCollabRooms();")


def test_fork_groups_and_focus_inbox_coexist_with_pinned_chatbar():
    """Focus/Pinned/All/Archive scopes render alongside the pinned chat bar.

    The scope tabs and attention inbox markup were dropped in a refactor while
    their backend, styles, handlers and 15s poll all stayed, leaving
    /api/attention unreachable from the UI and Archive/Restore with no entry
    point. Both surfaces are expected to be present.
    """
    assert "/fork?harness=" in HTML
    assert "sessionSupportsFork" in HTML
    assert 'class="session-scope-tabs"' in HTML
    assert "setSessionScope('focus')" in HTML
    assert "loadSessionArchives" in HTML
    assert "storedSessionScope) ? storedSessionScope : 'all'" in HTML
    assert "includes(scope) ? scope : 'all'" in HTML
    assert "_LS_SESSION_SCOPE" in HTML
    assert "forkParentSessionId" in HTML
    assert "buildForkGroups" in HTML
    assert "function sessionLineageNodeId" in HTML
    assert "const parentByNodeId = new Map()" in HTML
    assert "aliasToNodeId.get(scopedParentId)" in HTML
    assert "const forkGroupCollapsed = ref(new Set())" in HTML
    assert "if (forkGroupCollapsed.value.has(group.key)) return false" in HTML
    assert "forkGroupCollapsed.value = collapsed" in HTML
    assert 'class="fork-group-header"' in HTML
    assert "sidebarSessionEntries" in HTML
    assert "waitForForkDiscovery" in HTML
    assert "isForkingSession" in HTML
    assert "forkMode: 'fast'" in HTML
    assert "Fast fork as {{ t.label }}" in HTML
    assert "sessionSupportsCrossFork" in HTML
    assert "setSessionScope('pinned')" in HTML
    # The pinned *chat bar* replaced the older pinned topbar/menu/sidebar; that
    # consolidation stays in place.
    assert 'class="pinned-topbar"' not in HTML
    assert 'class="pinned-menu"' not in HTML
    assert 'class="pinned-sidebar"' not in HTML
    assert 'class="pinned-chatbar"' in HTML
    assert 'class="pinned-chatbar-item"' in HTML
    assert "selectPinnedSession(pin)" in HTML
    assert "pinMatchesTmuxRow" in HTML
    assert "mergeAgentSessions" in HTML
    assert "Locating pinned session" in HTML
    assert "pinnedTopbarItems" in HTML
    assert "pinnedTopbarLabel" in HTML
    assert "pinnedTopbarTitle" in HTML
    assert 'class="attention-list"' in HTML
    assert "/api/attention?limit=100" in HTML
    assert "Unpin session" in HTML
    assert ':tabindex="sessionScope === \'focus\' ? 0 : -1"' in HTML
    assert "moveSessionScope" in HTML
    assert "attentionUndo" in HTML
    assert "attentionUndoTimer" not in HTML
    assert "Marked as seen" in HTML
    assert "Pin one with its star button" in HTML
    assert "Archive session" in HTML
    assert "Restore session" in HTML
    assert "Session is unavailable or not visible" in HTML
    assert 'class="pinned-tabs"' not in HTML
    assert 'id="session-tab-btw"' not in HTML
    assert 'id="session-panel-btw"' not in HTML
    assert "selectedSessionBtwItems" not in HTML
    assert "openBtwComposer" not in HTML
    assert "loadInbox" not in HTML
    assert "MOSS Inbox" not in HTML
    assert "BTW Inbox" not in HTML
    assert "BTW task" not in HTML


def test_canvas_tab_exposes_session_mind_map_workflow():
    assert 'id="session-tab-canvas"' in HTML
    assert 'aria-controls="session-panel-canvas"' in HTML
    assert 'id="session-panel-canvas" class="canvas-view" role="tabpanel"' in HTML
    assert "loadCanvas(true)" in HTML
    assert "fetch(`/api/canvas?sync=${sync ? 'true' : 'false'}`)" in HTML
    assert "fetch('/api/canvas/sync', { method: 'POST' })" in HTML
    assert "fetch('/api/canvas', {" in HTML
    assert "method: 'PUT'" in HTML
    assert "startCanvasNodeDrag" in HTML
    assert "saveCanvasLayout" in HTML
    assert "canvasRenderableEdges" in HTML
    assert "canvas-minimap" in HTML
    assert "selectSession(found)" in HTML
    assert ':aria-label="canvasNodeAriaLabel(node)"' in HTML
    assert "function canvasNodeAriaLabel(node)" in HTML
    assert "sessionKind, sessionKey, sessionHistoryKey, agentDisplayName" in HTML
    assert "function scheduleCanvasFit()" in HTML
    assert "window.addEventListener('resize', scheduleCanvasFit)" in HTML
    assert "window.removeEventListener('resize', scheduleCanvasFit)" in HTML
    assert "const readableMinZoom = stage.clientWidth <= 520 ? 0.55 : 0.72" in HTML
    assert "const columns = stageWidth <= 520 ? 2 : stageWidth >= 1400 ? 5 : 4" in HTML
    assert "function isCanvasDegenerateLayout()" in HTML
    assert "if (sync && isCanvasDegenerateLayout()) autoLayoutCanvas()" in HTML
    assert "ordered.forEach((node, index) => placeGrid(node, index))" in HTML


def test_canvas_mobile_keeps_toolbar_touchable_and_remote_tab_visible():
    responsive = HTML.split("/* ── Responsive ── */", 1)[1]
    mobile = responsive.split("@media (max-width: 768px)", 1)[1]

    assert "display: none" in _rule(mobile, ".canvas-minimap")
    toolbar = _rule(mobile, ".canvas-toolbar")
    assert "flex-wrap: wrap" in toolbar
    assert "overflow-x: hidden" in toolbar
    assert "min-height: 44px" in _rule(mobile, ".canvas-toolbar .btn-ghost")
    assert "flex: 1 1 72px" in _rule(mobile, ".canvas-toolbar .btn-ghost")
    assert "width: 220px" in _rule(mobile, ".canvas-node")
    # fd7c96f made the terminal tab the phone's Remote tmux entry point, so it
    # stays visible on mobile instead of being hidden.
    assert ".header-actions-shell .header-actions #session-tab-terminal { display: inline-flex; }" in mobile
    assert '>Inbox <span v-if="attentionItems.length"' in HTML
