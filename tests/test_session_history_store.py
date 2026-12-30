from types import SimpleNamespace
import os
import subprocess
import time

from moss.services import session_history_store as store


def test_bcecmd_fallback_prefers_repo_binary(monkeypatch, tmp_path):
    repo_bcecmd = tmp_path / "repo" / "bin" / "bcecmd"
    repo_bcecmd.parent.mkdir(parents=True)
    repo_bcecmd.write_text("#!/bin/sh\n")
    monkeypatch.setattr(store, "BCECMD", str(tmp_path / "missing-bcecmd"))
    monkeypatch.setattr(store, "REPO_BCECMD", repo_bcecmd)
    monkeypatch.setattr(store, "PDC_ENV_DIR", tmp_path / "missing-pdc-env")

    assert store._bcecmd_path() == str(repo_bcecmd)


def test_bos_conf_path_prefers_env_then_repo_default(monkeypatch, tmp_path):
    repo_conf = tmp_path / "repo" / "config" / "bos_config"
    repo_conf.mkdir(parents=True)
    pdc_conf = tmp_path / "pdc" / "bos_config"
    pdc_conf.mkdir(parents=True)
    monkeypatch.setattr(store, "REPO_BOS_CONF_PATH", repo_conf)
    monkeypatch.setattr(store, "PDC_ENV_DIR", tmp_path / "pdc")
    monkeypatch.delenv("MOSS_SESSION_BOS_CONF_PATH", raising=False)

    assert store._bos_conf_path() == str(repo_conf)

    env_conf = tmp_path / "env_bos_config"
    env_conf.mkdir()
    monkeypatch.setenv("MOSS_SESSION_BOS_CONF_PATH", str(env_conf))

    assert store._bos_conf_path() == str(env_conf)


def test_run_bos_cp_uses_repo_conf_path_by_default(monkeypatch, tmp_path):
    calls = []
    local_path = tmp_path / "snapshot.sqlite3"
    local_path.write_text("db")
    bcecmd = tmp_path / "bcecmd"
    bcecmd.write_text("#!/bin/sh\n")
    repo_conf = tmp_path / "repo" / "config" / "bos_config"
    repo_conf.mkdir(parents=True)
    monkeypatch.setattr(store, "_bcecmd_path", lambda: str(bcecmd))
    monkeypatch.setattr(store, "REPO_BOS_CONF_PATH", repo_conf)
    monkeypatch.setattr(store, "PDC_ENV_DIR", tmp_path / "missing-pdc")
    monkeypatch.delenv("MOSS_SESSION_BOS_CONF_PATH", raising=False)

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(store.subprocess, "run", fake_run)

    result = store._run_bos_cp(local_path, "bos://bucket/path/snapshot.sqlite3")

    assert result["success"]
    assert calls == [[
        str(bcecmd),
        "--conf-path",
        str(repo_conf),
        "bos",
        "cp",
        str(local_path),
        "bos://bucket/path/snapshot.sqlite3",
    ]]


def test_run_bos_cp_honors_explicit_conf_path(monkeypatch, tmp_path):
    calls = []
    local_path = tmp_path / "snapshot.sqlite3"
    local_path.write_text("db")
    bcecmd = tmp_path / "bcecmd"
    bcecmd.write_text("#!/bin/sh\n")
    conf_path = tmp_path / "bos_config"
    conf_path.mkdir()
    monkeypatch.setattr(store, "_bcecmd_path", lambda: str(bcecmd))
    monkeypatch.setattr(store, "REPO_BOS_CONF_PATH", tmp_path / "missing-repo-conf")
    monkeypatch.setattr(store, "PDC_ENV_DIR", tmp_path / "missing-pdc")
    monkeypatch.setenv("MOSS_SESSION_BOS_CONF_PATH", str(conf_path))

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(store.subprocess, "run", fake_run)

    result = store._run_bos_cp(local_path, "bos://bucket/path/snapshot.sqlite3")

    assert result["success"]
    assert calls == [[
        str(bcecmd),
        "--conf-path",
        str(conf_path),
        "bos",
        "cp",
        str(local_path),
        "bos://bucket/path/snapshot.sqlite3",
    ]]


def test_run_bos_cp_strips_progress_noise_from_errors(monkeypatch, tmp_path):
    local_path = tmp_path / "snapshot.sqlite3"
    local_path.write_text("db")
    bcecmd = tmp_path / "bcecmd"
    bcecmd.write_text("#!/bin/sh\n")
    monkeypatch.setattr(store, "_bcecmd_path", lambda: str(bcecmd))
    monkeypatch.setattr(store, "REPO_BOS_CONF_PATH", tmp_path / "missing-repo-conf")
    monkeypatch.setattr(store, "PDC_ENV_DIR", tmp_path / "missing-pdc")
    monkeypatch.delenv("MOSS_SESSION_BOS_CONF_PATH", raising=False)

    def fake_run(_cmd, **_kwargs):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="progress bar for copy upload:/tmp/snapshot.sqlite3\n[________________________________________________________________] 0.00% ? p/s 0s\nupload failed: AccessDenied",
        )

    monkeypatch.setattr(store.subprocess, "run", fake_run)

    result = store._run_bos_cp(local_path, "bos://bucket/path/snapshot.sqlite3")

    assert not result["success"]
    assert result["error"] == "upload failed: AccessDenied"


def test_run_bos_cp_reports_timeout_with_output(monkeypatch, tmp_path):
    local_path = tmp_path / "snapshot.sqlite3"
    local_path.write_text("db")
    bcecmd = tmp_path / "bcecmd"
    bcecmd.write_text("#!/bin/sh\n")
    monkeypatch.setattr(store, "_bcecmd_path", lambda: str(bcecmd))

    def fake_run(_cmd, **_kwargs):
        raise subprocess.TimeoutExpired(_cmd, 180, stderr=b"[____] 0.00% ? p/s 0s\nnetwork stalled")

    monkeypatch.setattr(store.subprocess, "run", fake_run)

    result = store._run_bos_cp(local_path, "bos://bucket/path/snapshot.sqlite3")

    assert not result["success"]
    assert "timeout after" in result["error"]
    assert "network stalled" in result["error"]


def test_sync_and_snapshot_persists_sessions_and_messages(monkeypatch, tmp_path):
    db_path = tmp_path / "persist" / "moss_sessions.sqlite3"
    snapshot_dir = tmp_path / "gpfs_snapshots"
    monkeypatch.setattr(store, "DB_PATH", db_path)
    monkeypatch.setattr(store, "SNAPSHOT_DIR", snapshot_dir)
    monkeypatch.setattr(store, "annotate_agent_session", lambda session: session)
    monkeypatch.setattr(store, "BOS_BACKUP_ENABLED", False)

    fake_session = {
        "sessionId": "s1",
        "localSessionId": "s1",
        "globalSessionId": "local:codex:s1",
        "fleetNodeId": "local",
        "harness": "codex",
        "cwd": "/tmp/project",
        "title": "project",
        "alive": True,
        "status": "running",
        "messageCount": 2,
        "capabilities": {"history": True},
        "ownerUserId": "user:alice",
        "ownerUsername": "Alice",
    }
    fake_history = {
        "success": True,
        "messages": [
            {"uuid": "m1", "role": "user", "content": "hello", "timestamp": "2026-01-01T00:00:00Z"},
            {"uuid": "m2", "role": "assistant", "parts": [{"type": "text", "text": "world"}]},
        ],
    }
    fake_registry = SimpleNamespace(
        discover_sessions=lambda: [fake_session],
        history=lambda *_args: fake_history,
    )
    monkeypatch.setattr(store, "default_registry", fake_registry)

    result = store.sync_and_snapshot()

    assert result["success"]
    assert result["sync"]["sessionCount"] == 1
    assert result["sync"]["messageCount"] == 2
    assert db_path.exists()
    assert (snapshot_dir / "moss_sessions.latest.sqlite3").exists()
    assert (snapshot_dir / "moss_sessions.latest.json").exists()
    owner_snapshot = snapshot_dir / "users" / "user-alice" / "moss_sessions.latest.sqlite3"
    assert owner_snapshot.exists()

    status = store.get_store_status()
    assert status["sessionCount"] == 1
    assert status["messageCount"] == 2
    assert status["lastSync"]["status"] == "ok"
    assert status["lastSnapshot"]["message_count"] == 2

    with store.sqlite3.connect(owner_snapshot) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sessions WHERE owner_user_id = 'user:alice'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2


def test_owner_snapshot_filters_other_users(monkeypatch, tmp_path):
    db_path = tmp_path / "persist" / "moss_sessions.sqlite3"
    snapshot_dir = tmp_path / "gpfs_snapshots"
    monkeypatch.setattr(store, "DB_PATH", db_path)
    monkeypatch.setattr(store, "SNAPSHOT_DIR", snapshot_dir)
    monkeypatch.setattr(store, "BOS_BACKUP_ENABLED", False)
    store.init_db()
    now = store._now()
    with store._connect() as conn:
        alice = {
            "sessionId": "alice-session",
            "localSessionId": "alice-session",
            "globalSessionId": "local:codex:alice-session",
            "harness": "codex",
            "ownerUserId": "user:alice",
            "ownerUsername": "Alice",
        }
        bob = {
            "sessionId": "bob-session",
            "localSessionId": "bob-session",
            "globalSessionId": "local:codex:bob-session",
            "harness": "codex",
            "ownerUserId": "user:bob",
            "ownerUsername": "Bob",
        }
        alice_key = store._upsert_session(conn, alice, now)
        bob_key = store._upsert_session(conn, bob, now)
        store._upsert_messages(conn, alice_key, [{"uuid": "a1", "role": "user", "content": "alice secret"}], now)
        store._upsert_messages(conn, bob_key, [{"uuid": "b1", "role": "user", "content": "bob secret"}], now)

    store.snapshot_database(snapshot_dir)

    alice_snapshot = snapshot_dir / "users" / "user-alice" / "moss_sessions.latest.sqlite3"
    with store.sqlite3.connect(alice_snapshot) as conn:
        rows = conn.execute("SELECT session_id, owner_user_id FROM sessions").fetchall()
        text = "\n".join(r[0] for r in rows)
        assert rows == [("alice-session", "user:alice")]
        assert "bob-session" not in text
        messages = conn.execute("SELECT content_text FROM messages").fetchall()
        assert messages == [("alice secret",)]


def test_snapshot_uploads_gpfs_snapshots_to_bos(monkeypatch, tmp_path):
    db_path = tmp_path / "persist" / "moss_sessions.sqlite3"
    snapshot_dir = tmp_path / "gpfs_snapshots"
    uploaded = []
    monkeypatch.setattr(store, "DB_PATH", db_path)
    monkeypatch.setattr(store, "SNAPSHOT_DIR", snapshot_dir)
    monkeypatch.setattr(store, "BOS_BACKUP_ENABLED", True)
    monkeypatch.setattr(store, "BOS_SNAPSHOT_PREFIX", "bos://bucket/moss")
    monkeypatch.setattr(store, "BOS_UPLOAD_MODE", "latest")
    monkeypatch.setattr(
        store,
        "_run_bos_cp",
        lambda local_path, bos_uri: uploaded.append((str(local_path), bos_uri)) or {
            "success": True,
            "localPath": str(local_path),
            "bosUri": bos_uri,
        },
    )
    store.init_db()
    now = store._now()
    with store._connect() as conn:
        session = {
            "sessionId": "alice-session",
            "localSessionId": "alice-session",
            "globalSessionId": "local:codex:alice-session",
            "harness": "codex",
            "ownerUserId": "user:alice",
            "ownerUsername": "Alice",
        }
        key = store._upsert_session(conn, session, now)
        store._upsert_messages(conn, key, [{"uuid": "a1", "role": "user", "content": "alice"}], now)

    result = store.snapshot_database(snapshot_dir)

    assert result["success"]
    assert result["bosBackup"]["success"]
    uris = [uri for _, uri in uploaded]
    assert "bos://bucket/moss/moss_sessions.latest.sqlite3" in uris
    assert "bos://bucket/moss/moss_sessions.latest.json" in uris
    assert "bos://bucket/moss/users/user-alice/moss_sessions.latest.sqlite3" in uris
    assert "bos://bucket/moss/users/user-alice/moss_sessions.latest.json" in uris
    assert not any(".20" in uri and uri.endswith(".sqlite3") for uri in uris)
    assert (snapshot_dir / "moss_sessions.bos_manifest.json").exists()

    status = store.get_store_status()
    assert status["owners"][0]["ownerUserId"] == "user:alice"
    assert status["latestSnapshotMetadata"]["bosBackup"]["success"]

    uploaded.clear()
    result2 = store.snapshot_database(snapshot_dir)
    uris2 = [uri for _, uri in uploaded]
    assert result2["bosBackup"]["success"]
    assert result2["bosBackup"]["skipped"]
    assert "bos://bucket/moss/moss_sessions.latest.sqlite3" not in uris2
    assert "bos://bucket/moss/users/user-alice/moss_sessions.latest.sqlite3" not in uris2


def test_prune_snapshot_files_keeps_latest_and_retention_window(monkeypatch, tmp_path):
    snapshot_dir = tmp_path / "snapshots"
    owner_dir = snapshot_dir / "users" / "user-alice"
    owner_dir.mkdir(parents=True)
    now = time.time()

    def make_file(directory, name, age_days):
        path = directory / name
        path.write_text("db")
        ts = now - age_days * 86400
        path.touch()
        os.utime(path, (ts, ts))
        return path

    old_root = make_file(snapshot_dir, "moss_sessions.20260101T000000Z.sqlite3", 30)
    keep_root = make_file(snapshot_dir, "moss_sessions.20260720T000000Z.sqlite3", 1)
    latest_root = make_file(snapshot_dir, "moss_sessions.latest.sqlite3", 30)
    old_owner = make_file(owner_dir, "moss_sessions.20260101T000000Z.sqlite3", 30)
    keep_owner = make_file(owner_dir, "moss_sessions.20260720T000000Z.sqlite3", 1)
    latest_owner = make_file(owner_dir, "moss_sessions.latest.sqlite3", 30)

    monkeypatch.setattr(store, "SNAPSHOT_RETENTION_DAYS", 7)
    monkeypatch.setattr(store, "SNAPSHOT_RETENTION_COUNT", 1)

    result = store.prune_snapshot_files(snapshot_dir)

    assert result["enabled"] is True
    assert not old_root.exists()
    assert not old_owner.exists()
    assert keep_root.exists()
    assert keep_owner.exists()
    assert latest_root.exists()
    assert latest_owner.exists()
