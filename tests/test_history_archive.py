"""Unit tests for the one-click BOS history archive.

No real BOS access: the bcecmd upload is monkeypatched. Exercises artifact
discovery, the guard rails (missing config / transcript / wrong harness), a
successful pack+upload, and the background job registry.
"""

import os
import tarfile
import time

import pytest

from moss.services import history_archive as ha


def _make_home(tmp_path, sid, *, cwd_slug="-root-proj", with_transcript=True,
               with_subagents=True, with_file_history=True, with_session_env=True):
    """Build a fake owner claude home populated with session artifacts."""
    home = tmp_path / "home"
    proj = home / "projects" / cwd_slug
    proj.mkdir(parents=True)
    if with_transcript:
        (proj / f"{sid}.jsonl").write_text('{"type":"user"}\n{"type":"assistant"}\n')
    if with_subagents:
        sub = proj / sid / "subagents"
        sub.mkdir(parents=True)
        (sub / "agent-a1.jsonl").write_text('{"x":1}\n')
    if with_file_history:
        fh = home / "file-history" / sid
        fh.mkdir(parents=True)
        (fh / "v1").write_text("snapshot")
    if with_session_env:
        se = home / "session-env" / sid
        se.mkdir(parents=True)
        (se / "env.json").write_text("{}")
    return home


@pytest.fixture
def stage(tmp_path, monkeypatch):
    """Redirect the local staging dir into the test's tmp dir."""
    d = tmp_path / "stage"
    d.mkdir()
    monkeypatch.setattr(ha, "_STAGE_DIR", str(d))
    return d


def test_find_history_artifacts(tmp_path, monkeypatch):
    sid = "3196d719-8939-421e-b834-376f5c7bf0f3"
    home = _make_home(tmp_path, sid)
    rels = ha._find_history_artifacts(str(home), sid)
    assert any(r.endswith(f"{sid}.jsonl") for r in rels)
    assert any(r.endswith(os.path.join("projects", "-root-proj", sid)) or r.endswith(sid) for r in rels)
    assert any(r == os.path.join("file-history", sid) for r in rels)
    assert any(r == os.path.join("session-env", sid) for r in rels)


def test_archive_rejects_non_claude(tmp_path, monkeypatch):
    res = ha.archive_session_history("sid", "user:x", harness="codex")
    assert res["ok"] is False and "claude" in res["error"].lower()


def test_archive_no_transcript(tmp_path, monkeypatch, stage):
    sid = "11111111-1111-1111-1111-111111111111"
    home = _make_home(tmp_path, sid, with_transcript=False)
    monkeypatch.setattr(ha, "owner_harness_home", lambda uid, h: str(home))
    monkeypatch.setattr(ha, "_load_bos_config", lambda: {"ak": "a", "sk": "s", "bucket": "b"})
    res = ha.archive_session_history(sid, "user:x", "claude")
    assert res["ok"] is False and "transcript" in res["error"].lower()


def test_archive_no_config(tmp_path, monkeypatch, stage):
    sid = "22222222-2222-2222-2222-222222222222"
    home = _make_home(tmp_path, sid)
    monkeypatch.setattr(ha, "owner_harness_home", lambda uid, h: str(home))
    monkeypatch.setattr(ha, "_load_bos_config", lambda: None)
    res = ha.archive_session_history(sid, "user:x", "claude")
    assert res["ok"] is False and "not configured" in res["error"].lower()


def test_archive_success_uploads(tmp_path, monkeypatch, stage):
    sid = "33333333-3333-3333-3333-333333333333"
    home = _make_home(tmp_path, sid)
    monkeypatch.setattr(ha, "owner_harness_home", lambda uid, h: str(home))
    monkeypatch.setattr(ha, "_load_bos_config", lambda: {
        "bcecmd": "/usr/bin/true", "ak": "AK", "sk": "SK",
        "bucket": "demo-bucket", "prefix": "data/alice/session-archives",
        "public_base": "https://storage.example.com",
    })

    captured = {}

    class _Proc:
        returncode = 0
        stdout = "[1] objects uploaded. [0] objects upload failed"
        stderr = ""

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return _Proc()

    monkeypatch.setattr(ha.subprocess, "run", fake_run)
    monkeypatch.setattr(ha.os.path, "isfile", lambda p: True)  # pretend bcecmd exists

    res = ha.archive_session_history(sid, "user:alice", "claude")
    assert res["ok"] is True, res
    assert res["bosPath"].startswith("bos://demo-bucket/data/alice/session-archives/")
    assert res["httpsUrl"].startswith("https://storage.example.com/demo-bucket/")
    assert res["entries"] >= 4  # transcript + subagents dir + file-history + session-env
    # a real tarball was written locally and is valid gzip
    assert os.path.isfile(res["localPath"])
    with tarfile.open(res["localPath"], "r:gz") as tf:
        names = tf.getnames()
    assert any(n.endswith(f"{sid}.jsonl") for n in names)
    # bcecmd was invoked with the bos cp verb to the right destination
    assert "cp" in captured["cmd"] and res["bosPath"] in captured["cmd"]


def test_archive_upload_failure_surfaced(tmp_path, monkeypatch, stage):
    sid = "44444444-4444-4444-4444-444444444444"
    home = _make_home(tmp_path, sid)
    monkeypatch.setattr(ha, "owner_harness_home", lambda uid, h: str(home))
    monkeypatch.setattr(ha, "_load_bos_config", lambda: {
        "bcecmd": "/usr/bin/true", "ak": "AK", "sk": "SK", "bucket": "b",
    })
    monkeypatch.setattr(ha.os.path, "isfile", lambda p: True)

    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "AccessDenied"

    monkeypatch.setattr(ha.subprocess, "run", lambda cmd, **k: _Proc())
    res = ha.archive_session_history(sid, "user:x", "claude")
    assert res["ok"] is False and "AccessDenied" in res["error"]


def test_background_job_lifecycle(monkeypatch):
    monkeypatch.setattr(ha, "archive_session_history",
                        lambda sid, owner, harness="claude": {"ok": True, "bosPath": "bos://b/k"})
    job_id = ha.start_archive_job("sid", "user:x", "claude")
    assert ha.get_archive_job(job_id)["status"] in ("running", "done")
    for _ in range(50):
        job = ha.get_archive_job(job_id)
        if job["status"] != "running":
            break
        time.sleep(0.02)
    job = ha.get_archive_job(job_id)
    assert job["status"] == "done"
    assert job["result"]["ok"] is True
    assert ha.get_archive_job("nope") is None
