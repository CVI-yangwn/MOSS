"""One-click archive of a session's full history to BOS.

Bundles every artifact MOSS keeps for a Claude session — the main
transcript JSONL, its subagent transcripts, file-history and session-env — into
a single tarball and uploads it to object storage, so agent history is
preserved even after the session and its owner home are gone.

BOS credentials are read from ``~/.moss/bos_archive.json`` (never
committed) so no secret is hardcoded here. Shape::

    {
      "bcecmd": "/usr/local/bin/bcecmd",
      "ak": "…", "sk": "…",
      "bucket": "your-bucket-name",
      "prefix": "moss/session-archives",
      "public_base": "https://storage.example.com"   # optional; omit if not public-read
    }
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid

try:
    from ..agent_secrets import owner_harness_home
except ImportError:  # pragma: no cover - script/pytest import fallback
    from agent_secrets import owner_harness_home  # type: ignore

_CONFIG_PATH = os.path.expanduser("~/.moss/bos_archive.json")
_STAGE_DIR = os.path.expanduser("~/.moss/history_archives")


def _load_bos_config() -> dict | None:
    try:
        with open(_CONFIG_PATH) as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    if not (cfg.get("ak") and cfg.get("sk") and cfg.get("bucket")):
        return None
    return cfg


def _find_history_artifacts(home: str, session_id: str) -> list[str]:
    """Return paths (relative to ``home``) of every artifact for the session."""
    rels: list[str] = []
    # Main transcript + its subagents dir live under projects/<slug>/.
    for jsonl in glob.glob(os.path.join(home, "projects", "*", f"{session_id}.jsonl")):
        rels.append(os.path.relpath(jsonl, home))
        subdir = jsonl[: -len(".jsonl")]  # projects/<slug>/<sid>/
        if os.path.isdir(subdir):
            rels.append(os.path.relpath(subdir, home))
    for extra in ("file-history", "session-env"):
        p = os.path.join(home, extra, session_id)
        if os.path.exists(p):
            rels.append(os.path.relpath(p, home))
    return rels


def archive_session_history(session_id: str, owner_user_id: str, harness: str = "claude") -> dict:
    """Bundle a session's history and upload it to BOS.

    Returns a dict with ok/bosPath/httpsUrl/sizeBytes/localPath, or ok=False+error.
    """
    if harness != "claude":
        return {"ok": False, "error": f"history archive supports claude only (got {harness})"}

    home = owner_harness_home(owner_user_id, harness)
    if not home or not os.path.isdir(home):
        return {"ok": False, "error": "owner home not found"}

    rels = _find_history_artifacts(home, session_id)
    if not any(r.endswith(f"{session_id}.jsonl") for r in rels):
        return {"ok": False, "error": "no history transcript found for this session"}

    cfg = _load_bos_config()
    if not cfg:
        return {"ok": False, "error": f"BOS archive not configured — create {_CONFIG_PATH}"}

    os.makedirs(_STAGE_DIR, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    tar_name = f"claude-session-{session_id}_{ts}.tar.gz"
    tar_path = os.path.join(_STAGE_DIR, tar_name)

    # Transcripts are text and compress well even at level 1, which roughly
    # halves the packing time versus the default — the network upload, not the
    # ratio, dominates the total, so trade a little size for speed.
    entries = 0
    with tarfile.open(tar_path, "w:gz", compresslevel=1) as tf:
        for rel in rels:
            tf.add(os.path.join(home, rel), arcname=rel)
        entries = len(tf.getmembers())

    size = os.path.getsize(tar_path)

    bcecmd = cfg.get("bcecmd") or shutil.which("bcecmd") or "/usr/local/bin/bcecmd"
    if not os.path.isfile(bcecmd):
        return {"ok": False, "error": f"bcecmd not found at {bcecmd}", "localPath": tar_path}

    bucket = cfg["bucket"].strip().strip("/")
    prefix = (cfg.get("prefix") or "").strip().strip("/")
    key = f"{prefix}/{tar_name}" if prefix else tar_name
    dest = f"bos://{bucket}/{key}"

    conf_dir = tempfile.mkdtemp(prefix="moss_bos_", dir=_STAGE_DIR)
    try:
        with open(os.path.join(conf_dir, "credentials"), "w") as f:
            f.write(f"[Defaults]\nAk = {cfg['ak']}\nSk = {cfg['sk']}\nSts = \n")
        open(os.path.join(conf_dir, "config"), "w").close()
        proc = subprocess.run(
            [bcecmd, "--conf-path", conf_dir, "bos", "cp", tar_path, dest],
            capture_output=True, text=True, timeout=300,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0 or "objects uploaded" not in out or "[1] objects upload failed" in out:
            return {"ok": False, "error": f"BOS upload failed: {out.strip()[-300:]}",
                    "localPath": tar_path}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "BOS upload timed out", "localPath": tar_path}
    finally:
        shutil.rmtree(conf_dir, ignore_errors=True)

    result = {
        "ok": True,
        "bosPath": dest,
        "sizeBytes": size,
        "entries": entries,
        "localPath": tar_path,
    }
    public_base = (cfg.get("public_base") or "").strip().rstrip("/")
    if public_base:
        result["httpsUrl"] = f"{public_base}/{bucket}/{key}"
    return result


# ── Background jobs ───────────────────────────────────────────────────────
# Packing + upload takes a few seconds, so the endpoint runs it off-thread and
# returns a jobId immediately; the UI polls get_archive_job for the result.
_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()
_JOBS_MAX = 200


def _prune_jobs_locked() -> None:
    if len(_JOBS) <= _JOBS_MAX:
        return
    # Drop the oldest finished jobs first.
    finished = sorted(
        (jid for jid, j in _JOBS.items() if j.get("status") != "running"),
        key=lambda jid: _JOBS[jid].get("startedAt", 0),
    )
    for jid in finished[: len(_JOBS) - _JOBS_MAX]:
        _JOBS.pop(jid, None)


def start_archive_job(session_id: str, owner_user_id: str, harness: str = "claude") -> str:
    """Kick off an archive in the background; returns a job id to poll."""
    job_id = uuid.uuid4().hex
    with _JOBS_LOCK:
        _JOBS[job_id] = {"status": "running", "startedAt": time.time(),
                         "sessionId": session_id}
        _prune_jobs_locked()

    def _run() -> None:
        try:
            res = archive_session_history(session_id, owner_user_id, harness)
            status = "done" if res.get("ok") else "error"
        except Exception as exc:  # noqa: BLE001 — never let the thread die silently
            res = {"ok": False, "error": str(exc)}
            status = "error"
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
            if job is not None:
                job.update({"status": status, "result": res, "finishedAt": time.time()})

    threading.Thread(target=_run, name=f"archive-{job_id[:8]}", daemon=True).start()
    return job_id


def get_archive_job(job_id: str) -> dict | None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job is not None else None
