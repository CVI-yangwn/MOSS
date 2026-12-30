from pathlib import Path

HTML = Path('moss/static/index.html').read_text()

def test_group_member_discovery_is_heterogeneous_and_stale_while_error():
    assert "const groupMemberSessionsByHarness = new Map()" in HTML
    assert "Promise.allSettled(requested.map" in HTML
    assert "requestSeq !== groupMemberRefreshSeq" in HTML
    assert "data.length || !groupMemberSessionsByHarness.has(harness)" in HTML
    assert "canonicalUiHarness(h)" in HTML
    assert "const groupFamilyRows = Array.from(familyRowsByKey.values())" in HTML
    assert "expandForkFamilies(groupFamilyRows, explicitMembers)" in HTML
    assert "const focusedKeys = new Set" in HTML
    assert "A child may be visible through a share while its parent is not" in HTML
    assert "memberNodeIds.length === 1 && !persistedGroupIds.has(rootNodeId)" in HTML
    assert "const persistedForkFamilies = ref([])" in HTML
    assert "forkFamilies" in HTML
    assert "persisted:${persisted.id}" in HTML
    assert "for (const family of persistedForkFamilies.value || [])" in HTML
    assert "Never substitute a surviving fork relative" in HTML
    assert "persistedForkMemberForSession(session)?.ended" in HTML
    assert "A killed member remains a durable group anchor" not in HTML
    assert "const id = parts.slice(2).join(':');" not in HTML
    assert "sessionLineageNodeId(entry.session)" in HTML


def test_fork_family_is_visible_and_tree_rows_are_labeled():
    assert "only an explicit user collapse hides its children" in HTML
    assert "branchLabel: entry.depth === 0 ? 'parent' : 'fork'" in HTML
    assert "const members = expandForkFamilies(groupFamilyRows, explicitMembers)" in HTML
    assert "buildForkGroups(members).forEach" in HTML
    assert "nested: true" in HTML
    assert "depth: entry.depth + 1" in HTML
    assert "nested-in-session-group" in HTML
    assert "sessionRowStyle(entry)" in HTML
