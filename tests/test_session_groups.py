"""Manual session groups: the sidebar's user-curated grouping overlay.

Groups store session *keys*, never sessions, so group edits can never destroy
work. Membership is exclusive so the sidebar never has to arbitrate between two
groups claiming the same row.
"""

import json

import pytest

from moss.auth import CurrentUser
from moss import ownership


def _user(name: str) -> CurrentUser:
    return CurrentUser(user_id=f"user:{name}", username=name, authenticated=True)


@pytest.fixture
def state(tmp_path, monkeypatch):
    path = tmp_path / "owners.json"
    monkeypatch.setattr(ownership, "STATE_FILE", str(path))
    return path


def test_create_group_starts_empty_and_persists(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "  Paper   work ")

    assert group["id"].startswith("grp_")
    assert group["name"] == "Paper work"  # whitespace collapsed
    assert group["members"] == []
    assert group["order"] == 0
    assert ownership.list_session_groups(user) == [group]
    assert json.loads(state.read_text())["session_groups"][user.user_id][0]["id"] == group["id"]


def test_blank_name_falls_back_to_placeholder(state):
    group = ownership.create_session_group(_user("alice"), "   ")
    assert group["name"] == "New group"


def test_groups_are_per_user(state):
    alice, bob = _user("alice"), _user("bob")
    ownership.create_session_group(alice, "Alice work")

    assert [g["name"] for g in ownership.list_session_groups(alice)] == ["Alice work"]
    assert ownership.list_session_groups(bob) == []


def test_add_member_then_remove(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "Dota")

    groups = ownership.set_session_group_member(user, group["id"], "local:pi:abc123", member=True)
    assert groups[0]["members"] == ["local:pi:abc123"]

    groups = ownership.set_session_group_member(user, group["id"], "local:pi:abc123", member=False)
    assert groups[0]["members"] == []


def test_membership_is_exclusive_across_groups(state):
    user = _user("alice")
    first = ownership.create_session_group(user, "First")
    second = ownership.create_session_group(user, "Second")

    ownership.set_session_group_member(user, first["id"], "key-1", member=True)
    groups = ownership.set_session_group_member(user, second["id"], "key-1", member=True)

    by_id = {g["id"]: g for g in groups}
    assert by_id[first["id"]]["members"] == []
    assert by_id[second["id"]]["members"] == ["key-1"]


def test_remove_with_dash_group_drops_from_all_groups(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "Only")
    ownership.set_session_group_member(user, group["id"], "key-1", member=True)

    # Empty group id = "drag back out of whatever group holds it".
    groups = ownership.set_session_group_member(user, "", "key-1", member=False)
    assert groups[0]["members"] == []


def test_add_member_to_missing_group_raises(state):
    with pytest.raises(KeyError):
        ownership.set_session_group_member(_user("alice"), "grp_nope", "key-1", member=True)


def test_member_key_is_required(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "G")
    with pytest.raises(ValueError):
        ownership.set_session_group_member(user, group["id"], "   ", member=True)


def test_duplicate_add_does_not_duplicate_member(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "G")
    ownership.set_session_group_member(user, group["id"], "key-1", member=True)
    groups = ownership.set_session_group_member(user, group["id"], "key-1", member=True)
    assert groups[0]["members"] == ["key-1"]


def test_update_renames_recolors_and_collapses(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "Old")

    updated = ownership.update_session_group(
        user, group["id"], {"name": "New name", "color": "#ff0000", "collapsed": True}
    )

    assert updated["name"] == "New name"
    assert updated["color"] == "#ff0000"
    assert updated["collapsed"] is True
    assert ownership.list_session_groups(user)[0]["name"] == "New name"


def test_new_groups_get_distinct_colors(state):
    """Groups are told apart by colour, so two of them must never look alike."""
    user = _user("alice")
    colors = [ownership.create_session_group(user, f"G{i}")["color"] for i in range(6)]

    assert all(colors), "every group needs a colour to render its accent rail"
    assert len(set(colors)) == len(colors)


def test_colors_repeat_only_after_the_palette_runs_out(state):
    user = _user("alice")
    palette_size = len(ownership._GROUP_PALETTE)
    colors = [
        ownership.create_session_group(user, f"G{i}")["color"]
        for i in range(palette_size + 2)
    ]

    assert len(set(colors[:palette_size])) == palette_size
    # The overflow reuses the palette rather than falling back to no colour.
    assert all(c in ownership._GROUP_PALETTE for c in colors)


def test_an_explicit_color_is_honoured_and_not_reassigned(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "G", color="#123456")
    assert group["color"] == "#123456"

    # A later group must not steal it, and reading must not overwrite it.
    other = ownership.create_session_group(user, "H")
    assert other["color"] != "#123456"
    assert ownership.list_session_groups(user)[0]["color"] == "#123456"


def test_non_color_values_are_rejected(state):
    """The colour lands in a CSS custom property, so only hex literals pass.

    A rejected value leaves the group on a palette colour rather than blank, since
    blank would render as the shared theme accent.
    """
    user = _user("alice")
    group = ownership.create_session_group(user, "G")

    for bad in ["red; background:url(x)", "var(--accent)", "#12345", "rgb(1,2,3)"]:
        updated = ownership.update_session_group(user, group["id"], {"color": bad})
        assert updated["color"] in ownership._GROUP_PALETTE, bad

    assert ownership.update_session_group(user, group["id"], {"color": "#ABC"})["color"] == "#abc"


def test_normalization_drops_unsafe_stored_colors(state):
    assert ownership._normalize_group({"id": "g", "color": "red;background:url(x)"})["color"] == ""
    assert ownership._normalize_group({"id": "g", "color": "#AABBCC"})["color"] == "#aabbcc"


def test_legacy_colorless_groups_are_backfilled_distinctly(state):
    """Groups predating colours must not all render with the theme accent."""
    user = _user("alice")
    state.write_text(
        json.dumps(
            {
                "session_groups": {
                    user.user_id: [
                        {"id": "grp_a", "name": "A", "color": "", "order": 0, "members": []},
                        {"id": "grp_b", "name": "B", "color": "", "order": 1, "members": []},
                        {"id": "grp_c", "name": "C", "color": "#123456", "order": 2, "members": []},
                    ]
                }
            }
        )
    )

    groups = ownership.list_session_groups(user)
    colors = [g["color"] for g in groups]

    assert len(set(colors)) == 3
    assert colors[2] == "#123456"  # an explicit choice survives the backfill


def test_update_can_replace_members_wholesale(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "G")

    updated = ownership.update_session_group(user, group["id"], {"members": ["b", "a", "b", "  "]})

    assert updated["members"] == ["b", "a"]  # order kept, dupes and blanks dropped


def test_update_order_moves_group_and_renumbers(state):
    user = _user("alice")
    first = ownership.create_session_group(user, "First")
    second = ownership.create_session_group(user, "Second")
    third = ownership.create_session_group(user, "Third")

    ownership.update_session_group(user, third["id"], {"order": 0})

    assert [g["name"] for g in ownership.list_session_groups(user)] == ["Third", "First", "Second"]
    assert [g["order"] for g in ownership.list_session_groups(user)] == [0, 1, 2]
    assert first["id"] and second["id"]  # sanity: ids were distinct


def test_update_missing_group_raises_keyerror(state):
    with pytest.raises(KeyError):
        ownership.update_session_group(_user("alice"), "grp_nope", {"name": "x"})


def test_archive_and_restore_group_preserves_structure_and_independent_archives(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "Project", "#123456")
    ownership.set_session_group_member(user, group["id"], "local:claude:a", member=True)
    ownership.set_session_group_member(user, group["id"], "local:codex:b", member=True)
    ownership.archive_session(user, {"key": "local:claude:a", "title": "Already archived"})

    archived = ownership.archive_session_group(user, group["id"])

    assert archived["group"]["archivedAt"] > 0
    assert archived["group"]["name"] == "Project"
    assert archived["group"]["color"] == "#123456"
    assert archived["group"]["members"] == ["local:claude:a", "local:codex:b"]
    by_key = {item["key"]: item for item in archived["archives"]}
    assert "archiveGroupId" not in by_key["local:claude:a"]
    assert by_key["local:codex:b"]["archiveGroupId"] == group["id"]

    restored = ownership.restore_session_group(user, group["id"])

    assert restored["group"]["archivedAt"] == 0
    assert [item["key"] for item in restored["archives"]] == ["local:claude:a"]
    assert restored["groups"][0]["members"] == ["local:claude:a", "local:codex:b"]


def test_archive_unknown_group_raises_keyerror(state):
    with pytest.raises(KeyError):
        ownership.archive_session_group(_user("alice"), "grp_missing")
    with pytest.raises(KeyError):
        ownership.restore_session_group(_user("alice"), "grp_missing")


def test_delete_group_leaves_other_groups_and_their_members(state):
    user = _user("alice")
    keep = ownership.create_session_group(user, "Keep")
    drop = ownership.create_session_group(user, "Drop")
    ownership.set_session_group_member(user, keep["id"], "key-keep", member=True)
    ownership.set_session_group_member(user, drop["id"], "key-drop", member=True)

    groups = ownership.delete_session_group(user, drop["id"])

    assert [g["name"] for g in groups] == ["Keep"]
    assert groups[0]["members"] == ["key-keep"]


def test_deleting_unknown_group_is_a_noop(state):
    user = _user("alice")
    ownership.create_session_group(user, "Keep")
    groups = ownership.delete_session_group(user, "grp_nope")
    assert [g["name"] for g in groups] == ["Keep"]


def test_group_name_is_length_capped(state):
    group = ownership.create_session_group(_user("alice"), "x" * 500)
    assert len(group["name"]) == ownership._GROUP_NAME_MAX


def test_group_count_is_capped(state):
    user = _user("alice")
    for i in range(ownership._GROUP_MAX_COUNT):
        ownership.create_session_group(user, f"G{i}")
    with pytest.raises(ValueError):
        ownership.create_session_group(user, "one too many")


def test_corrupt_state_rows_are_ignored(state):
    user = _user("alice")
    good = ownership.create_session_group(user, "Good")
    raw = json.loads(state.read_text())
    raw["session_groups"][user.user_id].extend(["not a dict", {"name": "no id"}, 42])
    state.write_text(json.dumps(raw))

    groups = ownership.list_session_groups(user)

    assert [g["id"] for g in groups] == [good["id"]]


def test_groups_survive_alongside_pins_and_archives(state):
    user = _user("alice")
    ownership.pin_session(user, {"key": "key-1", "title": "Pinned"})
    ownership.archive_session(user, {"key": "key-2", "title": "Archived"})
    group = ownership.create_session_group(user, "Mixed")
    ownership.set_session_group_member(user, group["id"], "key-1", member=True)

    assert [p["key"] for p in ownership.list_session_pins(user)] == ["key-1"]
    assert [a["key"] for a in ownership.list_session_archives(user)] == ["key-2"]
    assert ownership.list_session_groups(user)[0]["members"] == ["key-1"]


def test_fork_family_persists_members_and_marks_killed_member_ended(state):
    user = CurrentUser("user:alice", "alice", True)

    first = ownership.register_fork_family_member(
        user,
        parent_session_id="parent",
        child_session_id="child-1",
        parent_harness="claude",
        child_harness="claude",
    )
    second = ownership.register_fork_family_member(
        user,
        parent_session_id="parent",
        child_session_id="child-2",
        parent_harness="claude",
        child_harness="claude",
    )

    assert first["id"] == second["id"]
    family = ownership.list_fork_families(user)[0]
    assert {member["sessionId"] for member in family["members"]} == {"parent", "child-1", "child-2"}

    updated = ownership.mark_fork_family_member_ended({"sessionId": "parent", "harness": "claude"})
    assert updated == {"updated": 1}
    family = ownership.list_fork_families(user)[0]
    parent = next(member for member in family["members"] if member["sessionId"] == "parent")
    assert parent["ended"] is True
    assert {member["sessionId"] for member in family["members"]} == {"parent", "child-1", "child-2"}


def test_fork_inherits_parent_manual_group_with_native_child_key(state):
    user = CurrentUser("user:alice", "alice", True)
    group = ownership.create_session_group(user, "project")
    ownership.set_session_group_member(user, group["id"], "local:claude:parent", member=True)

    ownership.register_fork_family_member(
        user, parent_session_id="parent", child_session_id="child",
        parent_harness="claude", child_harness="codex",
        parent_meta={"sessionId": "parent", "harness": "claude"},
        child_meta={"sessionId": "child", "localSessionId": "child", "harness": "codex"},
    )

    assert ownership.list_session_groups(user)[0]["members"] == [
        "local:claude:parent", "local:codex:child",
    ]
    context = ownership.session_group_context(user, {
        "sessionId": "child", "localSessionId": "child", "harness": "codex",
    })
    assert [item["name"] for item in context] == ["project"]


def test_fork_inherits_group_from_parent_tmux_alias(state):
    user = CurrentUser("user:alice", "alice", True)
    group = ownership.create_session_group(user, "project")
    ownership.set_session_group_member(user, group["id"], "local:pi:tmux:parent-pane", member=True)

    ownership.register_fork_family_member(
        user, parent_session_id="parent-id", child_session_id="child-id",
        parent_harness="pi", child_harness="dell-pi",
        parent_meta={"sessionId": "parent-id", "harness": "pi", "tmuxSession": "parent-pane:0.0"},
        child_meta={"sessionId": "child-id", "harness": "dell-pi"},
    )

    assert "local:dell-pi:child-id" in ownership.list_session_groups(user)[0]["members"]


def test_nested_fork_joins_existing_root_family(state):
    user = CurrentUser("user:alice", "alice", True)
    ownership.register_fork_family_member(
        user, parent_session_id="root", child_session_id="child",
        parent_harness="codex", child_harness="codex",
    )
    ownership.register_fork_family_member(
        user, parent_session_id="child", child_session_id="grandchild",
        parent_harness="codex", child_harness="codex",
    )

    families = ownership.list_fork_families(user)
    assert len(families) == 1
    by_id = {member["sessionId"]: member for member in families[0]["members"]}
    assert by_id["child"]["parentKey"] == "codex:root"
    assert by_id["grandchild"]["parentKey"] == "codex:child"


def test_remove_session_from_all_groups_covers_key_variants(state):
    """Killing a session prunes every membership key that references it."""
    alice, bob = _user("alice"), _user("bob")
    g1 = ownership.create_session_group(alice, "tmux-keyed")
    ownership.set_session_group_member(alice, g1["id"], "local:pi:tmux:pi-reviewer", member=True)
    g2 = ownership.create_session_group(alice, "id-keyed")
    ownership.set_session_group_member(alice, g2["id"], "local:claude:abc-123", member=True)
    g3 = ownership.create_session_group(bob, "cross-owner")
    ownership.set_session_group_member(bob, g3["id"], "local:pi:tmux:pi-reviewer", member=True)
    g4 = ownership.create_session_group(alice, "untouched")
    ownership.set_session_group_member(alice, g4["id"], "local:pi:tmux:other-pane", member=True)

    result = ownership.remove_session_from_all_groups({
        "harness": "pi",
        "localSessionId": "tmux:pi-reviewer",
        "tmuxSession": "pi-reviewer",
    })

    assert result["removed"] == 2
    assert sorted(result["groups"]) == ["user:alice:tmux-keyed", "user:bob:cross-owner"]
    members = {g["name"]: g["members"] for g in ownership.list_session_groups(alice)}
    assert members["tmux-keyed"] == []
    assert members["id-keyed"] == ["local:claude:abc-123"]
    assert members["untouched"] == ["local:pi:tmux:other-pane"]
    # Bob's namespace got pruned too — a dead reference is dead for everyone.
    assert ownership.list_session_groups(bob)[0]["members"] == []


def test_remove_session_from_all_groups_matches_global_and_node_keys(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "fleet")
    ownership.set_session_group_member(user, group["id"], "node-7:codex:01a0cc45", member=True)

    result = ownership.remove_session_from_all_groups({
        "harness": "codex",
        "localSessionId": "01a0cc45",
        "fleetNodeId": "node-7",
    })

    assert result["removed"] == 1
    assert ownership.list_session_groups(user)[0]["members"] == []


def test_remove_session_from_all_groups_no_match_is_noop(state):
    user = _user("alice")
    group = ownership.create_session_group(user, "G")
    ownership.set_session_group_member(user, group["id"], "local:claude:keep-me", member=True)

    result = ownership.remove_session_from_all_groups({
        "harness": "codex",
        "localSessionId": "does-not-exist",
    })

    assert result == {"removed": 0, "groups": []}
    assert ownership.list_session_groups(user)[0]["members"] == ["local:claude:keep-me"]
