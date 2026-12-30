"""MCP bearer-token store (no MCP SDK required)."""

import json
import os
import stat
import time

import pytest

from moss import mcp_auth
from moss.mcp_auth import MCP_PATH


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    """Point the store at a throwaway MOSS_HOME."""
    monkeypatch.setenv("MOSS_HOME", str(tmp_path))
    return tmp_path / "mcp_tokens.json"


def test_advertised_path_is_the_documented_one():
    # The API advertises MCP_PATH; the SDK route is registered at the same
    # constant in mcp_http (asserted in test_mcp_http, which needs the SDK).
    assert MCP_PATH == "/mcp"


def test_get_token_mints_once_and_persists_owner(store):
    first = mcp_auth.get_token("user:alice", "alice")
    assert first["token"].startswith(mcp_auth.TOKEN_PREFIX)
    assert (first["user_id"], first["username"]) == ("user:alice", "alice")

    second = mcp_auth.get_token("user:alice", "alice")
    assert second["token"] == first["token"]
    assert json.loads(store.read_text())["tokens"]["alice|user:alice"]["token"] == first["token"]


def test_store_file_is_owner_only(store):
    mcp_auth.get_token("user:alice", "alice")
    mode = stat.S_IMODE(os.stat(store).st_mode)
    assert mode == 0o600, oct(mode)


def test_get_token_requires_a_username(store):
    with pytest.raises(ValueError):
        mcp_auth.get_token("", "")


def test_verify_token_resolves_owner_and_rejects_everything_else(store):
    record = mcp_auth.get_token("user:alice", "alice")
    token = record["token"]

    resolved = mcp_auth.verify_token(token)
    assert resolved and resolved["username"] == "alice"

    for bad in ["", "   ", "nope", "moss-mcp-", token[:-1], token + "x", "Bearer " + token]:
        assert mcp_auth.verify_token(bad) is None, bad


def test_verify_token_rejects_revoked(store):
    token = mcp_auth.get_token("user:alice", "alice")["token"]
    assert mcp_auth.revoke_token("user:alice", "alice") is True
    assert mcp_auth.verify_token(token) is None
    # Revoking again reports "nothing was there" instead of raising.
    assert mcp_auth.revoke_token("user:alice", "alice") is False


def test_rotate_token_invalidates_the_previous_one(store):
    old = mcp_auth.get_token("user:alice", "alice")["token"]
    new = mcp_auth.rotate_token("user:alice", "alice")["token"]

    assert new != old
    assert mcp_auth.verify_token(old) is None
    resolved = mcp_auth.verify_token(new)
    assert resolved and resolved["username"] == "alice"


def test_tokens_are_isolated_per_owner(store):
    a = mcp_auth.get_token("user:alice", "alice")["token"]
    b = mcp_auth.get_token("user:someone", "someone")["token"]

    assert a != b
    assert mcp_auth.verify_token(a)["username"] == "alice"
    assert mcp_auth.verify_token(b)["username"] == "someone"
    assert len(mcp_auth.list_tokens()) == 2


def test_mask_hides_the_middle(store):
    token = mcp_auth.get_token("user:alice", "alice")["token"]
    masked = mcp_auth.mask(token)

    assert masked.startswith("moss-mcp-")
    assert token not in masked
    assert masked.endswith(token[-4:])
    assert mcp_auth.mask("") == ""


def test_touch_records_last_use_but_is_throttled(store):
    record = mcp_auth.get_token("user:alice", "alice")
    assert record["last_used_at"] == 0.0

    mcp_auth.touch(record, "10.0.0.9")
    first = record["last_used_at"]
    assert first > 0

    record["last_used_at"] = first
    mcp_auth.touch(record, "10.0.0.9")  # inside the write interval: no rewrite
    reloaded = mcp_auth.verify_token(record["token"])
    assert reloaded["last_used_at"] == pytest.approx(first)

    mcp_auth.touch(record, "10.0.0.10")  # different client rewrites immediately
    assert mcp_auth.verify_token(record["token"])["last_used_ip"] == "10.0.0.10"


def test_touch_ignores_a_stale_record(store):
    record = mcp_auth.get_token("user:alice", "alice")
    mcp_auth.rotate_token("user:alice", "alice")

    # The middleware holds the record it verified; after a rotation that record
    # is stale and must not resurrect itself over the new token.
    mcp_auth.touch(record, "10.0.0.9")
    current = mcp_auth.verify_token(record["token"])
    assert current is None
    assert mcp_auth.list_tokens()[0]["last_used_at"] == 0.0


def test_corrupt_store_degrades_to_empty_instead_of_crashing(store):
    store.write_text("{not json")
    record = mcp_auth.get_token("user:alice", "alice")
    assert mcp_auth.verify_token(record["token"])["username"] == "alice"


def test_expanded_home_is_honoured(store, tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_HOME", str(tmp_path / "nested" / "home"))
    mcp_auth.get_token("user:alice", "alice")
    assert (tmp_path / "nested" / "home" / "mcp_tokens.json").exists()


def test_last_used_write_interval_is_sane():
    assert 0 < mcp_auth._LAST_USED_WRITE_INTERVAL <= 300
    assert time.time() > 0  # keep the import honest
