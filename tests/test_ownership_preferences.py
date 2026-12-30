import json

import pytest

from moss.auth import CurrentUser
from moss import ownership


def _user(name: str, role: str = "user") -> CurrentUser:
    return CurrentUser(
        user_id=f"user:{name}",
        username=name,
        authenticated=True,
        role=role,
    )


def test_shared_sessions_are_visible_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    user = _user("alice")

    assert ownership.get_user_preferences(user) == {"show_shared_sessions": True}
    assert ownership.can_access_owner("user:shared", user)
    assert ownership.can_access_owner(None, user)


def test_user_can_hide_shared_and_unowned_sessions(tmp_path, monkeypatch):
    state_file = tmp_path / "owners.json"
    monkeypatch.setattr(ownership, "STATE_FILE", str(state_file))
    user = _user("alice")

    saved = ownership.set_user_preferences(user, show_shared_sessions=False)

    assert saved == {"show_shared_sessions": False}
    assert ownership.can_access_owner(user.user_id, user)
    assert not ownership.can_access_owner("user:shared", user)
    assert not ownership.can_access_owner(None, user)
    assert not ownership.can_access_owner("user:bob", user)
    assert json.loads(state_file.read_text())["user_preferences"][user.user_id]["show_shared_sessions"] is False


def test_session_pins_are_user_scoped(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))

    alice = CurrentUser("user:alice", "alice", True)
    bob = CurrentUser("user:bob", "bob", True)

    alice_pins = ownership.pin_session(alice, {
        "key": "local:pi:tmux:demo",
        "sessionId": "tmux:demo",
        "harness": "pi",
        "title": "demo",
        "cwd": "/tmp/demo",
    })
    ownership.pin_session(bob, {
        "key": "local:codex:tmux:demo",
        "sessionId": "tmux:demo",
        "harness": "codex",
        "title": "demo",
    })

    assert [p["key"] for p in alice_pins] == ["local:pi:tmux:demo"]
    assert [p["key"] for p in ownership.list_session_pins(bob)] == ["local:codex:tmux:demo"]

    ownership.unpin_session(alice, "local:pi:tmux:demo")

    assert ownership.list_session_pins(alice) == []
    assert [p["key"] for p in ownership.list_session_pins(bob)] == ["local:codex:tmux:demo"]


def test_session_archives_are_owner_scoped_and_reversible(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    alice = _user("alice")
    bob = _user("bob")

    archives = ownership.archive_session(alice, {
        "key": "local:pi:tmux:old", "sessionId": "tmux:old", "harness": "pi",
        "tmuxSession": "old", "title": "old run", "cwd": "/tmp/old",
    })

    assert archives[0]["tmuxSession"] == "old"
    assert ownership.list_session_archives(bob) == []
    assert ownership.unarchive_session(alice, "local:pi:tmux:old") == []

def test_filter_owned_uses_each_users_shared_preference(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    alice = _user("alice")
    bob = _user("bob")
    ownership.set_user_preferences(alice, show_shared_sessions=False)

    items = [
        {"name": "alice-session", "ownerUserId": alice.user_id},
        {"name": "bob-session", "ownerUserId": bob.user_id},
        {"name": "shared-session", "ownerUserId": "user:shared"},
        {"name": "external-session"},
    ]
    monkeypatch.setattr(ownership, "annotate_tmux", lambda item: item)

    alice_result = ownership.filter_owned(items, alice, "tmux")
    assert [item["name"] for item in alice_result] == ["alice-session", "external-session"]
    assert alice_result[1]["accessLevel"] == "claimable"
    assert [item["name"] for item in ownership.filter_owned(items, bob, "tmux")] == [
        "bob-session",
        "shared-session",
        "external-session",
    ]


def test_filter_owned_keeps_legacy_sessions_under_user_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    user = _user("alice")
    ownership.set_user_preferences(user, show_shared_sessions=False)

    items = [
        {
            "sessionId": "legacy-workspace",
            "harness": "codex",
            "cwd": "/root/paddlejob/workspace/alice/project",
        },
        {
            "sessionId": "legacy-gpfs",
            "harness": "claude",
            "cwd": "/root/paddlejob/gpfsspace-alice/project",
        },
        {
            "sessionId": "other-user",
            "harness": "codex",
            "cwd": "/root/paddlejob/workspace/bob/project",
        },
    ]

    result = ownership.filter_owned(items, user, "agent")

    assert [item["sessionId"] for item in result] == ["legacy-workspace", "legacy-gpfs"]
    assert all(item["ownerUserId"] == user.user_id for item in result)
    assert all(item["accessLevel"] == "owner" for item in result)


def test_admin_can_access_all_sessions_but_list_respects_shared_preference(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    admin = _user("admin", role="admin")
    ownership.set_user_preferences(admin, show_shared_sessions=False)

    assert ownership.can_access_owner("user:shared", admin)
    assert ownership.can_access_owner(None, admin)
    assert ownership.can_access_owner("user:someone-else", admin)
    items = [
        {"name": "mine", "ownerUserId": admin.user_id},
        {"name": "shared", "ownerUserId": "user:shared"},
        {"name": "other", "ownerUserId": "user:someone-else"},
    ]
    assert [item["name"] for item in ownership.filter_owned(items, admin, "agent")] == ["mine"]


def test_configured_admin_can_manage_all_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setenv("MOSS_ADMIN_USERS", "opsadmin")
    admin = _user("opsadmin")
    other = _user("other")
    session = {"sessionId": "session-1", "ownerUserId": other.user_id}

    assert admin.is_admin
    assert not other.is_admin
    assert ownership.can_read_session(session, admin)
    assert ownership.can_write_session(session, admin)
    assert ownership.can_manage_session(session, admin)


def test_user_can_claim_shared_agent_and_attached_tmux(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    alice = _user("alice")
    session = {"sessionId": "session-1", "inTmux": "worker-pane:0.0"}

    ok, error = ownership.claim_agent_session(session, alice)

    assert ok is True
    assert error == ""
    assert ownership.get_session_owner("session-1")["user_id"] == alice.user_id
    assert ownership.get_tmux_owner("worker-pane")["user_id"] == alice.user_id


def test_claim_agent_resolves_attached_tmux_when_metadata_lacks_tmux(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    monkeypatch.setattr(
        "moss.session_manager._find_session_tmux_pane",
        lambda session_id: ("worker-pane:0.0", 1234),
    )
    alice = _user("alice")

    ok, error = ownership.claim_agent_session({"sessionId": "session-1"}, alice)

    assert ok is True
    assert error == ""
    assert ownership.get_session_owner("session-1")["user_id"] == alice.user_id
    assert ownership.get_tmux_owner("worker-pane")["user_id"] == alice.user_id


def test_tmux_inherits_owner_from_linked_agent_session(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    alice = _user("alice")
    ownership.set_session_owner("session-1", alice)
    ownership.set_user_preferences(alice, show_shared_sessions=False)

    result = ownership.filter_owned([{"name": "worker-pane", "claudeSessionId": "session-1"}], alice, "tmux")

    assert [item["name"] for item in result] == ["worker-pane"]
    assert result[0]["ownerUserId"] == alice.user_id
    assert result[0]["accessLevel"] == "owner"
    assert ownership.get_tmux_owner("worker-pane")["user_id"] == alice.user_id


def test_user_cannot_claim_another_users_session(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    alice = _user("alice")
    bob = _user("bob")
    ownership.set_session_owner("session-1", bob)

    ok, error = ownership.claim_agent_session({"sessionId": "session-1"}, alice)

    assert ok is False
    assert "another user" in error
    assert ownership.get_session_owner("session-1")["user_id"] == bob.user_id


def test_session_share_read_and_write_permissions(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    owner = _user("owner")
    reader = _user("reader")
    writer = _user("writer")
    stranger = _user("stranger")
    session = {"sessionId": "session-1", "ownerUserId": owner.user_id}

    ownership.set_session_owner("session-1", owner)
    read_grant = ownership.grant_session_share("session-1", "reader", "read", owner)
    write_grant = ownership.grant_session_share("session-1", "writer", "write", owner)

    assert read_grant["permission"] == "read"
    assert write_grant["permission"] == "write"
    assert ownership.can_read_session(session, reader)
    assert not ownership.can_write_session(session, reader)
    assert ownership.can_read_session(session, writer)
    assert ownership.can_write_session(session, writer)
    assert not ownership.can_manage_session(session, writer)
    assert not ownership.can_read_session(session, stranger)


def test_default_local_operator_read_write_and_list_agree(tmp_path, monkeypatch):
    """The unauthenticated default identity must not see rows it cannot open.

    Regression: ``_visible_in_default_list`` and ``can_write_session`` both
    special-cased ``user:shared`` while ``can_read_session`` did not, so an
    owned session appeared in the sidebar, answered 403 on history/status, and
    still accepted sends.
    """
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    operator = CurrentUser(user_id="user:shared", username="shared", authenticated=False)
    owner = _user("alice")
    session = {"sessionId": "tmux:dell-pi", "harness": "pi", "ownerUserId": owner.user_id}

    ownership.set_session_owner("tmux:dell-pi", owner)

    assert ownership.is_local_operator(operator)
    assert ownership.can_read_session(session, operator)
    assert ownership.can_write_session(session, operator)
    listed = ownership.filter_owned([dict(session)], operator, "agent")
    assert [item["sessionId"] for item in listed] == ["tmux:dell-pi"]


def test_named_user_is_still_scoped_when_default_user_is_overridden(tmp_path, monkeypatch):
    """Setting MOSS_DEFAULT_USER (or logging in) restores per-owner separation."""
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    other = _user("bob")
    owner = _user("alice")
    session = {"sessionId": "tmux:dell-pi", "harness": "pi", "ownerUserId": owner.user_id}

    ownership.set_session_owner("tmux:dell-pi", owner)

    assert not ownership.is_local_operator(other)
    assert not ownership.can_read_session(session, other)
    assert not ownership.can_write_session(session, other)
    assert ownership.filter_owned([dict(session)], other, "agent") == []


def test_filter_owned_includes_sessions_shared_with_user(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    owner = _user("owner")
    reader = _user("reader")
    ownership.set_user_preferences(reader, show_shared_sessions=False)
    ownership.set_session_owner("session-1", owner)
    ownership.grant_session_share("session-1", "reader", "read", owner)

    items = [
        {"sessionId": "session-1", "ownerUserId": owner.user_id},
        {"sessionId": "session-2", "ownerUserId": "user:someone"},
    ]

    result = ownership.filter_owned(items, reader, "agent")

    assert [item["sessionId"] for item in result] == ["session-1"]
    assert result[0]["sharedWithMe"] is True
    assert result[0]["accessLevel"] == "read"


def test_session_share_is_scoped_by_harness(tmp_path, monkeypatch):
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "owners.json"))
    owner = _user("owner")
    reader = _user("reader")

    claude = {"sessionId": "same-id", "harness": "claude", "ownerUserId": owner.user_id}
    codex = {"sessionId": "same-id", "harness": "codex", "ownerUserId": owner.user_id}
    ownership.grant_session_share(ownership.session_share_key(claude), "reader", "read", owner)

    assert ownership.can_read_session(claude, reader)
    assert not ownership.can_read_session(codex, reader)


def test_session_display_name_is_per_user_and_surfaced_in_lists(tmp_path, monkeypatch):
    """Rename stores a per-user label without touching the tmux session name.

    The tmux name is part of the session id, so a real tmux rename would orphan
    ownership records, pins, archives and attention rows keyed by that id. The
    override therefore lives beside the other per-user state and is annotated
    onto listings as ``_customName``.
    """
    monkeypatch.setattr(ownership, "STATE_FILE", str(tmp_path / "session_owners.json"))
    user = _user("alice")
    other = _user("bob")

    assert ownership.list_session_names(user) == {}
    assert ownership.set_session_name(user, "tmux:dota-load", "  DOTA   load  ") == "DOTA load"
    assert ownership.list_session_names(user) == {"tmux:dota-load": "DOTA load"}
    # Another user does not inherit the label.
    assert ownership.list_session_names(other) == {}

    listing = ownership.filter_owned(
        [{"sessionId": "tmux:dota-load", "cwd": "/work/dota", "alive": True}],
        user,
        "agent",
    )
    assert listing and listing[0]["_customName"] == "DOTA load"

    # Empty name clears the override rather than storing a blank label.
    assert ownership.set_session_name(user, "tmux:dota-load", "   ") == ""
    assert ownership.list_session_names(user) == {}
    cleared = ownership.filter_owned(
        [{"sessionId": "tmux:dota-load", "cwd": "/work/dota", "alive": True}],
        user,
        "agent",
    )
    assert "_customName" not in cleared[0]

    with pytest.raises(ValueError):
        ownership.set_session_name(user, "  ", "name")
