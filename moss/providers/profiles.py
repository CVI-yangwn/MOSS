"""Opt-in canonical provider credential profiles.

V2 profiles are separate from legacy harness config. Deployment and reads do
not migrate, rewrite owner homes, or alter running sessions. Migration is an
explicit operation guarded by the V2 feature flag and an inter-process lock.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from cryptography.fernet import Fernet, InvalidToken

from .ebill import EBILL


MOSS_HOME = os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))
PROFILE_FILE = os.path.join(MOSS_HOME, "provider_profiles_v2.enc")
MASTER_KEY_FILE = os.path.join(MOSS_HOME, "provider_profiles_v2.key")
LOCK_FILE = os.path.join(MOSS_HOME, "provider_profiles_v2.lock")
BACKUP_DIR = os.path.join(MOSS_HOME, "provider-profile-backups")
SCHEMA_VERSION = 2
_CANONICAL_PROFILE = "default"
_THREAD_LOCK = threading.Lock()


def enabled() -> bool:
    return os.environ.get("MOSS_PROVIDER_CORE_V2", "0").strip().lower() in {"1", "true", "yes", "on"}


def _master_key(*, create: bool) -> bytes:
    try:
        key = Path(MASTER_KEY_FILE).read_bytes().strip()
    except FileNotFoundError:
        if not create:
            raise
        os.makedirs(os.path.dirname(MASTER_KEY_FILE), exist_ok=True)
        key = Fernet.generate_key()
        fd = os.open(MASTER_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, key + b"\n")
        finally:
            os.close(fd)
    if len(key) != 44:
        raise ValueError("invalid provider profile master key")
    return key


def _cipher(*, create_key: bool = False) -> Fernet:
    return Fernet(_master_key(create=create_key))


def _empty() -> dict[str, Any]:
    return {"schemaVersion": SCHEMA_VERSION, "owners": {}}


def _validate(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("schemaVersion") != SCHEMA_VERSION:
        raise ValueError("invalid provider profile schema")
    owners = data.get("owners")
    if owners is not None and not isinstance(owners, dict):
        raise ValueError("invalid provider profile owners")
    data.setdefault("owners", {})
    return data


def _read_encrypted(path: str = "", *, missing_ok: bool = True) -> dict[str, Any]:
    target = path or PROFILE_FILE
    if not os.path.isfile(target):
        if missing_ok:
            return _empty()
        raise FileNotFoundError(target)
    try:
        payload = _cipher().decrypt(Path(target).read_bytes())
        return _validate(json.loads(payload))
    except (InvalidToken, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot decrypt provider profile store: {target}") from exc


def _write_encrypted(data: dict[str, Any], path: str = "", *, exclusive: bool = False) -> None:
    target = path or PROFILE_FILE
    os.makedirs(os.path.dirname(target), exist_ok=True)
    encrypted = _cipher(create_key=True).encrypt(
        json.dumps(_validate(data), separators=(",", ":"), ensure_ascii=False).encode()
    )
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=Path(target).name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(encrypted)
        os.chmod(tmp, 0o600)
        if exclusive:
            os.link(tmp, target)
            os.unlink(tmp)
        else:
            os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextmanager
def _transaction() -> Iterator[None]:
    os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
    with _THREAD_LOCK:
        fd = os.open(LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def credential_fingerprint(api_key: str) -> str:
    return hashlib.sha256((api_key or "").encode()).hexdigest()[:16] if api_key else ""


def _owner_profile(owner_user_id: str) -> dict[str, Any] | None:
    if not enabled():
        return None
    owner = _read_encrypted().get("owners", {}).get(owner_user_id, {})
    profile = owner.get("profile") if isinstance(owner, dict) else None
    return dict(profile) if isinstance(profile, dict) else None


def _resolve_profile_for_launch(owner_user_id: str) -> dict[str, Any] | None:
    """Private launch-time resolver; callers must never return it via API."""
    return _owner_profile(owner_user_id)


def public_profiles(owner_user_id: str) -> dict[str, Any]:
    profile = _owner_profile(owner_user_id)
    public = None
    if profile:
        public = {
            "providerId": profile.get("providerId", EBILL.provider_id),
            "baseOrigin": profile.get("baseOrigin", EBILL.origin),
            "credentialFingerprint": profile.get("credentialFingerprint", ""),
            "hasCredential": bool(profile.get("apiKey")),
            "source": profile.get("source", "canonical"),
            "updatedAt": profile.get("updatedAt", ""),
        }
    return {"enabled": enabled(), "active": _CANONICAL_PROFILE if public else "", "profile": public}


def migrate_legacy_owner(owner_user_id: str) -> dict[str, Any]:
    """Copy one owner's legacy EBill credential after a verified encrypted backup.

    Legacy data is read-only and no harness home is rendered. The exact trusted
    EBill hostname is required; provider labels alone cannot bless another URL.
    """
    if not enabled():
        raise RuntimeError("MOSS_PROVIDER_CORE_V2 is disabled")
    from .. import agent_secrets  # local import avoids a module cycle

    with _transaction():
        current = _read_encrypted()
        existing_owner = current.get("owners", {}).get(owner_user_id, {})
        if isinstance(existing_owner, dict) and isinstance(existing_owner.get("profile"), dict):
            return {"migrated": False, "profile": _CANONICAL_PROFILE, "reason": "already_exists", "backup": ""}

        legacy = agent_secrets._load()  # exact encrypted store; never redacted public values
        owner = legacy.get("owners", {}).get(owner_user_id, {})
        candidates = []
        for harness in ("claude", "codex"):
            config = owner.get(harness, {}) if isinstance(owner.get(harness), dict) else {}
            configs = [(harness, config)]
            for source, candidate in configs:
                key = str(candidate.get("api_key") or candidate.get("apiKey") or "")
                base = str(candidate.get("base_url") or candidate.get("baseUrl") or "")
                if key and base and EBILL.has_trusted_host(base):
                    candidates.append((source, key, base))
        if not candidates:
            raise ValueError("owner has no legacy credential on the trusted EBill host")
        fingerprints = {credential_fingerprint(key) for _harness, key, _base in candidates}
        if len(fingerprints) != 1:
            raise ValueError("legacy harnesses use different EBill credentials; choose a canonical key explicitly")
        harness, api_key, base_url = candidates[0]

        os.makedirs(BACKUP_DIR, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        backup = os.path.join(
            BACKUP_DIR,
            f"legacy-{hashlib.sha256(owner_user_id.encode()).hexdigest()[:12]}-{stamp}.enc",
        )
        backup_data = {
            "schemaVersion": SCHEMA_VERSION,
            "owners": {},
            "backupType": "legacy-owner-before-provider-v2",
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "ownerUserId": owner_user_id,
            "legacyOwner": owner,
        }
        _write_encrypted(backup_data, backup, exclusive=True)
        backed_up = _read_encrypted(backup, missing_ok=False)
        if backed_up.get("ownerUserId") != owner_user_id or backed_up.get("legacyOwner") != owner:
            raise RuntimeError("encrypted legacy backup verification failed")

        profile = {
            "providerId": EBILL.provider_id,
            "baseOrigin": EBILL.anthropic_api_root(base_url),
            "apiKey": api_key,
            "credentialFingerprint": credential_fingerprint(api_key),
            "source": f"legacy:{harness}",
            "updatedAt": datetime.now(timezone.utc).isoformat(),
        }
        current.setdefault("owners", {})[owner_user_id] = {"profile": profile}
        _write_encrypted(current)
        return {
            "migrated": True,
            "profile": _CANONICAL_PROFILE,
            "providerId": EBILL.provider_id,
            "credentialFingerprint": profile["credentialFingerprint"],
            "backup": backup,
        }
