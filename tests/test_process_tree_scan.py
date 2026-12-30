"""Process-tree scanning and rollout-count caching used by harness discovery."""

import os


def test_descendant_pids_uses_single_proc_scan(monkeypatch):
    """Process-tree walks must not fork one `pgrep` per visited pid.

    Discovery walks every pane's subtree several times per pass; the pgrep
    version cost ~250 forks and ~4s per pass on a host with 20 panes, which is
    what made the UI feel sluggish.
    """
    from moss.agent_bridge import builtin

    monkeypatch.setattr(builtin, "_PROC_CHILDREN_CACHE", None)
    monkeypatch.setattr(
        builtin,
        "_proc_children_map",
        lambda: {100: [200, 201], 200: [300], 300: [], 201: []},
    )

    def explode(*_args, **_kwargs):
        raise AssertionError("process tree walk must not spawn subprocesses")

    monkeypatch.setattr(builtin.subprocess, "run", explode)

    assert sorted(builtin._descendant_pids(100)) == [100, 200, 201, 300]
    assert builtin._descendant_pids(999) == [999]


def test_proc_children_map_reads_ppid_with_spaces_in_comm(tmp_path, monkeypatch):
    from moss.agent_bridge import builtin

    proc = tmp_path / "proc"
    (proc / "77").mkdir(parents=True)
    # comm can contain spaces and parens, so ppid must be parsed after the last ")".
    (proc / "77" / "stat").write_text("77 (node (worker)) S 42 77 77 0 -1 0 0 0")
    (proc / "not-a-pid").mkdir()

    real_listdir, real_open = builtin.os.listdir, open
    monkeypatch.setattr(
        builtin.os,
        "listdir",
        lambda path: real_listdir(str(proc) if path == "/proc" else path),
    )
    monkeypatch.setattr(
        builtin,
        "open",
        lambda path, *a, **kw: real_open(str(proc / str(path)[len("/proc/"):]), *a, **kw),
        raising=False,
    )
    monkeypatch.setattr(builtin, "_PROC_CHILDREN_CACHE", None)

    assert builtin._proc_children_map() == {42: [77]}


def test_pi_message_count_is_cached_per_file_stat(tmp_path, monkeypatch):
    """Rollout counting must not re-parse an unchanged transcript.

    Candidate ranking counts messages for every rollout in a session dir on
    every discovery pass; multi-MB transcripts made that the dominant cost.
    """
    import json as _json

    from moss.agent_bridge import builtin

    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(
        "\n".join(
            _json.dumps({"type": "message", "message": {"role": role}})
            for role in ("user", "assistant", "toolResult", "system")
        )
        + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(builtin, "_PI_MESSAGE_COUNT_CACHE", {})
    reads = []
    real_open = builtin.open if hasattr(builtin, "open") else open

    def counting_open(path, *args, **kwargs):
        reads.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtin, "open", counting_open, raising=False)

    assert builtin._pi_jsonl_message_count(str(rollout)) == 3
    assert builtin._pi_jsonl_message_count(str(rollout)) == 3
    assert len(reads) == 1

    # Appending invalidates the cache entry (mtime + size change).
    with real_open(rollout, "a", encoding="utf-8") as fh:
        fh.write(_json.dumps({"type": "message", "message": {"role": "user"}}) + "\n")
    os.utime(rollout, (rollout.stat().st_atime + 5, rollout.stat().st_mtime + 5))

    assert builtin._pi_jsonl_message_count(str(rollout)) == 4
    assert len(reads) == 2


def test_pi_message_count_missing_file_is_zero(tmp_path, monkeypatch):
    from moss.agent_bridge import builtin

    monkeypatch.setattr(builtin, "_PI_MESSAGE_COUNT_CACHE", {})
    assert builtin._pi_jsonl_message_count(str(tmp_path / "nope.jsonl")) == 0
