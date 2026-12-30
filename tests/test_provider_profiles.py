import os
from pathlib import Path

import pytest

from moss import agent_secrets
from moss.providers import profiles


@pytest.fixture()
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(profiles, "MOSS_HOME", str(tmp_path / "moss"))
    monkeypatch.setattr(profiles, "PROFILE_FILE", str(tmp_path / "moss" / "provider_profiles_v2.enc"))
    monkeypatch.setattr(profiles, "MASTER_KEY_FILE", str(tmp_path / "moss" / "provider_profiles_v2.key"))
    monkeypatch.setattr(profiles, "LOCK_FILE", str(tmp_path / "moss" / "provider_profiles_v2.lock"))
    monkeypatch.setattr(profiles, "BACKUP_DIR", str(tmp_path / "moss" / "provider-profile-backups"))
    monkeypatch.setenv("MOSS_PROVIDER_CORE_V2", "1")
    return tmp_path


def test_migration_is_opt_in(stores, monkeypatch):
    monkeypatch.setenv("MOSS_PROVIDER_CORE_V2", "0")
    with pytest.raises(RuntimeError, match="disabled"):
        profiles.migrate_legacy_owner("user:alice")
    assert profiles._resolve_profile_for_launch("user:alice") is None
    assert profiles.public_profiles("user:alice") == {"enabled": False, "active": "", "profile": None}
    assert not os.path.exists(profiles.PROFILE_FILE)
    assert not os.path.exists(profiles.MASTER_KEY_FILE)


def test_migration_backs_up_then_copies_single_credential(stores):
    agent_secrets.set_owner_config("user:alice", "claude", {
        "base_url": "http://ebill.baidu-int.com",
        "api_key": "same-secret",
        "model": "claude-sonnet-5",
    })
    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "http://ebill.baidu-int.com/v1",
        "api_key": "same-secret",
        "model": "deepseek-v4.1-flash",
        "provider": "ebill",
    })
    legacy_before = Path(agent_secrets.SECRETS_FILE).read_bytes()

    result = profiles.migrate_legacy_owner("user:alice")

    assert result["migrated"] is True
    assert Path(result["backup"]).is_file()
    assert Path(result["backup"]).stat().st_mode & 0o777 == 0o600
    assert Path(profiles.MASTER_KEY_FILE).stat().st_mode & 0o777 == 0o600
    assert Path(agent_secrets.SECRETS_FILE).read_bytes() == legacy_before
    profile = profiles._resolve_profile_for_launch("user:alice")
    assert profile["providerId"] == "ebill"
    assert profile["baseOrigin"] == "http://ebill.baidu-int.com"
    assert profile["apiKey"] == "same-secret"
    assert profile["credentialFingerprint"] == result["credentialFingerprint"]
    assert b"same-secret" not in Path(profiles.PROFILE_FILE).read_bytes()
    assert b"same-secret" not in Path(result["backup"]).read_bytes()

    public = profiles.public_profiles("user:alice")
    assert public["active"] == "default"
    assert public["profile"]["hasCredential"] is True
    assert "apiKey" not in public["profile"]


def test_migration_requires_trusted_ebill_host(stores):
    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "https://attacker.example/v1", "api_key": "secret-a", "provider": "ebill",
    })
    with pytest.raises(ValueError, match="trusted EBill host"):
        profiles.migrate_legacy_owner("user:alice")
    assert not os.path.exists(profiles.PROFILE_FILE)


def test_migration_refuses_ambiguous_keys_before_backup(stores):
    agent_secrets.set_owner_config("user:alice", "claude", {
        "base_url": "http://ebill.baidu-int.com", "api_key": "secret-a",
    })
    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "http://ebill.baidu-int.com/v1", "api_key": "secret-b", "provider": "ebill",
    })

    with pytest.raises(ValueError, match="different"):
        profiles.migrate_legacy_owner("user:alice")

    assert not os.path.exists(profiles.PROFILE_FILE)
    assert not os.path.exists(profiles.BACKUP_DIR)


def test_migration_is_idempotent(stores):
    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "http://ebill.baidu-int.com/v1", "api_key": "secret-a", "provider": "ebill",
    })
    first = profiles.migrate_legacy_owner("user:alice")
    second = profiles.migrate_legacy_owner("user:alice")

    assert first["migrated"] is True
    assert second == {"migrated": False, "profile": "default", "reason": "already_exists", "backup": ""}
    assert len(list(Path(profiles.BACKUP_DIR).glob("*.enc"))) == 1
