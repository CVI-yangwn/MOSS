"""Regression tests for Claude session discovery."""

import io
import json
import os
import sqlite3
import time
from types import SimpleNamespace

import moss.session_manager as sm
import moss.paths as moss_paths


def _clear_discover_cache():
    # A prior stale-while-revalidate daemon may still be finishing. Wait before
    # deleting shared snapshots so it cannot repopulate them mid-test.
    with sm._TMUX_DISCOVERY_LOCK:
        pass
    for attr in ("_cache", "_cache_by_id", "_cache_time"):
        if hasattr(sm.discover_sessions, attr):
            delattr(sm.discover_sessions, attr)
        if hasattr(sm.discover_codex_sessions, attr):
            delattr(sm.discover_codex_sessions, attr)
        if hasattr(sm.list_tmux_sessions, attr):
            delattr(sm.list_tmux_sessions, attr)


def test_tmux_launcher_respects_moss_home(tmp_path, monkeypatch):
    moss_home = tmp_path / "personal-moss"
    monkeypatch.setenv("MOSS_HOME", str(moss_home))

    launcher = sm._write_tmux_launcher("owner-session", sm._tool_setup_parts() + ["export FOO='bar'"], "echo ok")

    assert launcher is not None
    assert str(launcher).startswith(str(moss_home / "launchers"))
    assert os.path.isfile(launcher)
    content = open(launcher, encoding="utf-8").read()
    assert f"source '{moss_home}/env.sh'" in content
    assert "source ~/.nvm/nvm.sh" not in content


def test_tool_lookup_scans_moss_tool_home(tmp_path, monkeypatch):
    tool_home = tmp_path / "tools"
    codex = tool_home / "npm-global" / "bin" / "codex"
    codex.parent.mkdir(parents=True)
    codex.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    codex.chmod(0o755)
    monkeypatch.setenv("MOSS_TOOL_HOME", str(tool_home))
    monkeypatch.setenv("PATH", "")

    assert sm._which_tool("codex") == str(codex)


def test_paths_include_owner_scoped_claude_homes(tmp_path, monkeypatch):
    default_home = tmp_path / "home"
    owner_claude = tmp_path / "agent_homes" / "user_alice-hash" / "claude"
    (default_home / ".claude" / "sessions").mkdir(parents=True)
    (default_home / ".claude" / "projects").mkdir(parents=True)
    (owner_claude / "sessions").mkdir(parents=True)
    (owner_claude / "projects").mkdir(parents=True)

    monkeypatch.setenv("MOSS_AGENT_HOMES_DIR", str(tmp_path / "agent_homes"))
    monkeypatch.setattr(moss_paths, "CANDIDATE_HOMES", {str(default_home)})
    monkeypatch.setattr(moss_paths, "CLAUDE_HOME", str(default_home / ".claude"))
    monkeypatch.setattr(moss_paths, "SESSIONS_DIR", str(default_home / ".claude" / "sessions"))
    monkeypatch.setattr(moss_paths, "PROJECTS_DIR", str(default_home / ".claude" / "projects"))
    monkeypatch.setattr(moss_paths, "CANDIDATE_CLAUDE_DIRS", [str(default_home / ".claude")])
    monkeypatch.setattr(moss_paths, "ALL_SESSION_DIRS", [str(default_home / ".claude" / "sessions")])
    monkeypatch.setattr(moss_paths, "ALL_PROJECTS_DIRS", [str(default_home / ".claude" / "projects")])

    assert str(owner_claude / "sessions") in moss_paths.get_session_dirs()
    assert str(owner_claude / "projects") in moss_paths.get_projects_dirs()


def test_scan_all_homes_switch_restricts_to_current_home(monkeypatch):
    monkeypatch.setenv("HOME", "/home/only-me")

    # Default (unset): restricted to the current HOME, no /proc scan.
    monkeypatch.delenv("MOSS_SCAN_ALL_HOMES", raising=False)
    assert moss_paths._scan_all_homes() is False
    assert moss_paths._build_candidate_homes() == {"/home/only-me"}

    # Enabled: opt in to multi-HOME /proc scanning.
    monkeypatch.setenv("MOSS_SCAN_ALL_HOMES", "1")
    assert moss_paths._scan_all_homes() is True


def test_daemon_roster_ignores_invalid_session_ids_and_null_started_at(tmp_path, monkeypatch):
    valid_sid = "12345678-1234-1234-1234-123456789abc"
    home = tmp_path / "home"
    roster_dir = home / ".claude" / "daemon"
    project_dir = home / ".claude" / "projects"
    roster_dir.mkdir(parents=True)
    project_dir.mkdir(parents=True)
    (project_dir / sm.cwd_to_slug(str(tmp_path))).mkdir()
    (project_dir / sm.cwd_to_slug(str(tmp_path)) / f"{valid_sid}.jsonl").write_text(json.dumps({
        "type": "assistant",
        "timestamp": "2026-08-05T01:02:03Z",
        "message": {"model": "claude-opus-4-6", "content": [{"type": "text", "text": "done"}]},
    }) + "\n")

    roster = {
        "workers": {
            "valid": {
                "sessionId": valid_sid,
                "pid": 12345,
                "cwd": str(tmp_path),
                "startedAt": None,
            },
            "invalid": {
                "sessionId": "../../../../etc/passwd",
                "pid": 12346,
                "cwd": str(tmp_path),
                "startedAt": 999,
            },
            "non_string": {
                "sessionId": 12345,
                "pid": 12347,
                "cwd": str(tmp_path),
                "startedAt": 1000,
            },
        }
    }
    (roster_dir / "roster.json").write_text(json.dumps(roster), encoding="utf-8")

    monkeypatch.setattr(sm, "CANDIDATE_HOMES", {str(home)})
    monkeypatch.setattr(sm, "PROJECTS_DIR", str(project_dir))
    monkeypatch.setattr(sm, "get_claude_config_dirs", lambda: [str(home / ".claude")])
    monkeypatch.setattr(sm, "get_session_dirs", lambda: [str(home / ".claude" / "sessions")])
    monkeypatch.setattr(sm, "get_projects_dirs", lambda: [str(project_dir)])
    monkeypatch.setattr(sm, "_collect_tmux_info", lambda: (set(), {}, {}))
    monkeypatch.setattr(sm, "_discover_from_running_processes", lambda candidates: None)
    monkeypatch.setattr(sm, "_append_codex_threads", lambda sessions, now: None)
    monkeypatch.setattr(sm, "is_pid_alive", lambda pid: False)
    _clear_discover_cache()

    sessions = sm.discover_sessions()

    assert [session["sessionId"] for session in sessions] == [valid_sid]
    assert sessions[0]["startedAt"] == 0
    assert sessions[0]["model"] == "claude-opus-4-6"


def test_discover_sessions_does_not_append_codex_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(sm, "CANDIDATE_HOMES", {str(tmp_path / "home")})
    monkeypatch.setattr(sm, "get_claude_config_dirs", lambda: [])
    monkeypatch.setattr(sm, "get_session_dirs", lambda: [])
    monkeypatch.setattr(sm, "get_projects_dirs", lambda: [])
    monkeypatch.setattr(sm, "_collect_tmux_info", lambda: (set(), {}, {}))
    monkeypatch.setattr(sm, "_discover_from_running_processes", lambda candidates: None)

    def fail_append(_sessions, _now):
        raise AssertionError("discover_sessions must stay Claude-only")

    monkeypatch.setattr(sm, "_append_codex_threads", fail_append)
    _clear_discover_cache()

    assert sm.discover_sessions() == []


def test_dedupe_alive_tmux_sessions_keeps_latest_for_same_pane():
    sessions = [
        {
            "sessionId": "old-live",
            "alive": True,
            "inTmux": "moss:0.0",
            "startedAt": 100,
            "lastActivity": "2026-07-15T08:02:15.785Z",
        },
        {
            "sessionId": "new-live",
            "alive": True,
            "inTmux": "moss:0.0",
            "startedAt": 200,
            "lastActivity": "2026-07-23T06:10:38.982Z",
        },
        {
            "sessionId": "dead-history",
            "alive": False,
            "inTmux": "moss:0.0",
            "startedAt": 50,
            "lastActivity": "2026-07-01T00:00:00.000Z",
        },
        {
            "sessionId": "other-pane",
            "alive": True,
            "inTmux": "hack_boy:0.0",
            "startedAt": 300,
        },
    ]

    result = sm._dedupe_alive_tmux_sessions(sessions)

    assert [s["sessionId"] for s in result] == ["new-live", "dead-history", "other-pane"]


def test_detect_agent_type_on_tty_uses_only_tmux_process_tree(monkeypatch):
    monkeypatch.setattr(sm, "_tmux_pane_roots_by_tty", lambda: {"pts/25": [100], "/dev/pts/25": [100]})
    monkeypatch.setattr(sm, "_agent_type_from_process_tree", lambda pid: "codex" if pid == 100 else None)

    assert sm._detect_agent_type_on_tty("/dev/pts/25") == "codex"


def test_agent_types_by_tty_does_not_scan_all_host_processes(monkeypatch):
    monkeypatch.setattr(
        sm,
        "_tmux_pane_roots_by_tty",
        lambda: {"pts/25": [100], "/dev/pts/25": [100], "pts/26": [200], "/dev/pts/26": [200]},
    )
    monkeypatch.setattr(sm, "_agent_type_from_process_tree", lambda pid: {100: "codex", 200: "pi"}.get(pid))
    monkeypatch.setattr(
        sm.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("full-host ps must not run")),
    )

    assert sm._agent_types_by_tty() == {
        "pts/25": "codex",
        "/dev/pts/25": "codex",
        "pts/26": "pi",
        "/dev/pts/26": "pi",
    }


def test_find_claude_pids_on_ttys_walks_only_selected_panes(monkeypatch):
    monkeypatch.setattr(sm, "_tmux_pane_roots_by_tty", lambda: {"pts/25": [100], "/dev/pts/25": [100]})
    monkeypatch.setattr(sm, "_process_tree_pids", lambda pid: [pid, 101, 102])
    monkeypatch.setattr(sm, "_is_agent_process", lambda pid, kind: kind == "claude" and pid == 102)

    assert sm._find_claude_pids_on_ttys({"/dev/pts/25"}) == [(102, "/dev/pts/25")]


def test_check_tmux_waiting_uses_short_cache(monkeypatch):
    calls = []
    sm._TMUX_WAITING_CACHE.clear()
    sm._TMUX_WAITING_REFRESHING.clear()

    def fake_run(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="permission required\n❯ Continue?\n")

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    first = sm.check_tmux_waiting("sid", "pane:0.0")
    deadline = time.time() + 2
    while "pane:0.0" in sm._TMUX_WAITING_REFRESHING and time.time() < deadline:
        time.sleep(0.01)
    second = sm.check_tmux_waiting("sid", "pane:0.0")

    assert first is None
    assert second and second["waiting"] is True
    assert len([c for c in calls if c[0][1:2] == ["capture-pane"]]) == 1


def test_list_tmux_sessions_single_flight_returns_stale_snapshot(monkeypatch):
    sm.list_tmux_sessions._cache = [{"name": "cached"}]
    sm.list_tmux_sessions._cache_time = 0
    assert sm._TMUX_DISCOVERY_LOCK.acquire(blocking=False)
    try:
        monkeypatch.setattr(
            sm,
            "_list_tmux_sessions_refresh",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("duplicate refresh")),
        )
        assert sm.list_tmux_sessions(force_refresh=True) == [{"name": "cached"}]
    finally:
        sm._TMUX_DISCOVERY_LOCK.release()
        for attr in ("_cache", "_cache_time"):
            if hasattr(sm.list_tmux_sessions, attr):
                delattr(sm.list_tmux_sessions, attr)


def test_list_tmux_sessions_stale_cache_refreshes_in_background(monkeypatch):
    import threading

    refreshed = threading.Event()
    sm.list_tmux_sessions._cache = [{"name": "stale"}]
    sm.list_tmux_sessions._cache_time = 0

    def fake_refresh(*_args, **_kwargs):
        sm.list_tmux_sessions._cache = [{"name": "fresh"}]
        sm.list_tmux_sessions._cache_time = time.time()
        refreshed.set()
        return [{"name": "fresh"}]

    monkeypatch.setattr(sm, "_list_tmux_sessions_refresh", fake_refresh)
    try:
        assert sm.list_tmux_sessions() == [{"name": "stale"}]
        assert refreshed.wait(2)
        assert sm.list_tmux_sessions() == [{"name": "fresh"}]
    finally:
        for attr in ("_cache", "_cache_time"):
            if hasattr(sm.list_tmux_sessions, attr):
                delattr(sm.list_tmux_sessions, attr)


def test_list_tmux_sessions_marks_codex_separately(monkeypatch):
    if hasattr(sm.list_tmux_sessions, "_cache"):
        delattr(sm.list_tmux_sessions, "_cache")
    if hasattr(sm.list_tmux_sessions, "_cache_time"):
        delattr(sm.list_tmux_sessions, "_cache_time")
    monkeypatch.setattr(sm, "discover_sessions", lambda: [])
    monkeypatch.setattr(sm, "_detect_agent_type_on_tty", lambda tty: "codex")

    def fake_run(args, **kwargs):
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(
                returncode=0,
                stdout="rio\t1781654400\t1\t0\t1781654500\t\tcodex\t\tgpt-5.5\t\t\tparent-session\tlegacy-parent\n",
            )
        if args[:3] == ["tmux", "list-panes", "-a"]:
            return SimpleNamespace(returncode=0, stdout="rio\tnode\t/work/RIO\t/dev/pts/25\n")
        if args[:3] == ["tmux", "list-panes", "-t"]:
            return SimpleNamespace(returncode=0, stdout="node\t/work/RIO\t/dev/pts/25\n")
        if args[:3] == ["tmux", "show-environment", "-t"]:
            return SimpleNamespace(returncode=0, stdout="CC_AGENT_TYPE=codex\nCODEX_MODEL=gpt-5.5\n")
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)

    sessions = sm.list_tmux_sessions()

    assert sessions == [{
        "name": "rio",
        "created": 1781654400,
        "activity": 1781654500,
        "windowCount": 1,
        "attached": False,
        "paneCount": 1,
        "cwd": "/work/RIO",
        "cwdShort": "RIO",
        "hasAgent": True,
        "hasClaude": False,
        "hasCodex": True,
        "hasAgy": False,
        "hasHermes": False,
        "agentType": "codex",
        "model": "gpt-5.5",
        "forkParentSessionId": "parent-session",
        "claudeSessionId": None,
    }]


def test_list_tmux_sessions_does_not_treat_stale_agent_env_as_live(monkeypatch):
    for attr in ("_cache", "_cache_time"):
        if hasattr(sm.list_tmux_sessions, attr):
            delattr(sm.list_tmux_sessions, attr)
    monkeypatch.setattr(sm, "discover_sessions", lambda: [])
    monkeypatch.setattr(sm, "_agent_types_by_tty", lambda: {})

    def fake_run(args, **kwargs):
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(
                returncode=0,
                stdout="broken-fork\t1781654400\t1\t0\t1781654500\t\tcodex\t\tgpt-5.5\t\t\tparent-session\t\n",
            )
        if args[:3] == ["tmux", "list-panes", "-a"]:
            return SimpleNamespace(returncode=0, stdout="broken-fork\tbash\t/work/RIO\t/dev/pts/25\n")
        if args[:3] == ["tmux", "show-environment", "-t"]:
            return SimpleNamespace(
                returncode=0,
                stdout="CC_AGENT_TYPE=codex\nCODEX_MODEL=gpt-5.5\nMOSS_FORK_PARENT_SESSION_ID=parent-session\n",
            )
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)

    session = sm.list_tmux_sessions()[0]

    assert session["name"] == "broken-fork"
    assert session["hasAgent"] is False
    assert session["agentType"] is None
    assert session["forkParentSessionId"] == "parent-session"


def test_codex_model_falls_back_to_tui_status_footer(monkeypatch):
    def fake_run(args, **kwargs):
        assert args[:3] == ["tmux", "capture-pane", "-t"]
        return SimpleNamespace(
            returncode=0,
            stdout="› Implement {feature}\n\n  gpt-5.6-sol high · ~/project\n",
        )

    monkeypatch.setattr(sm.subprocess, "run", fake_run)

    assert sm._codex_model_from_tmux_footer("rio-3d") == "gpt-5.6-sol"


def test_list_tmux_sessions_prefers_codex_footer_over_stale_env(monkeypatch):
    for attr in ("_cache", "_cache_time"):
        if hasattr(sm.list_tmux_sessions, attr):
            delattr(sm.list_tmux_sessions, attr)
    monkeypatch.setattr(sm, "discover_sessions", lambda: [])
    monkeypatch.setattr(sm, "_agent_types_by_tty", lambda: {"/dev/pts/25": "codex", "pts/25": "codex"})

    def fake_run(args, **kwargs):
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(
                returncode=0,
                stdout="pi-moss-codex\t1781654400\t1\t0\t1781654500\t\tcodex\t\tdeepseek-v4-flash\t\t\t\t\n",
            )
        if args[:3] == ["tmux", "list-panes", "-a"]:
            return SimpleNamespace(returncode=0, stdout="pi-moss-codex\tnode\t/work/moss\t/dev/pts/25\n")
        if args[:4] == ["tmux", "capture-pane", "-t", "pi-moss-codex"]:
            return SimpleNamespace(
                returncode=0,
                stdout="› Summarize recent commits\n\n  gpt-5.5 medium · ~/work\n",
            )
        if args[:3] == ["tmux", "show-environment", "-t"]:
            return SimpleNamespace(returncode=0, stdout="CC_AGENT_TYPE=codex\nCODEX_MODEL=deepseek-v4-flash\n")
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)

    session = sm.list_tmux_sessions()[0]

    assert session["model"] == "gpt-5.5"


def test_codex_tail_info_reports_latest_turn_model(tmp_path):
    jsonl = tmp_path / "rollout.jsonl"
    jsonl.write_text("\n".join([
        json.dumps({"type": "turn_context", "timestamp": "2026-08-05T01:00:00Z", "payload": {"model": "gpt-old"}}),
        json.dumps({"type": "event_msg", "timestamp": "2026-08-05T01:00:01Z", "payload": {"type": "user_message", "message": "hello"}}),
        json.dumps({"type": "turn_context", "timestamp": "2026-08-05T01:00:02Z", "payload": {"model": "gpt-5.5"}}),
    ]) + "\n")

    count, last_user, timestamp, model = sm._codex_tail_info(str(jsonl))

    assert count == 1
    assert last_user == "hello"
    assert timestamp == "2026-08-05T01:00:01Z"
    assert model == "gpt-5.5"


def test_codex_discovery_does_not_match_by_cwd_only(tmp_path, monkeypatch):
    sid_a = "12345678-1234-1234-1234-123456789abc"
    sid_b = "22345678-1234-1234-1234-123456789abc"
    cwd_a = str(tmp_path / "project-a")
    cwd_b = str(tmp_path / "project-b")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project-a").mkdir()
    (tmp_path / "project-b").mkdir()

    def write_codex_jsonl(name, sid, cwd, timestamp):
        path = sessions_root / name
        path.write_text(
            json.dumps({
                "type": "session_meta",
                "payload": {"id": sid, "cwd": cwd, "timestamp": timestamp},
            }) + "\n" +
            json.dumps({
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {"type": "user_message", "message": f"prompt for {sid}"},
            }) + "\n",
            encoding="utf-8",
        )

    write_codex_jsonl("a.jsonl", sid_a, cwd_a, "2026-06-17T00:00:10Z")
    write_codex_jsonl("b.jsonl", sid_b, cwd_b, "2026-06-17T00:00:11Z")
    monkeypatch.setattr(sm, "CODEX_SESSIONS_DIR", str(sessions_root))

    def fake_run(args, **kwargs):
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(returncode=0, stdout="codex-b\t1781658009\ncodex-a\t1781658012\n")
        if args[:3] == ["tmux", "show-environment", "-t"]:
            return SimpleNamespace(returncode=1, stdout="")
        if args[:3] == ["tmux", "list-panes", "-t"]:
            return SimpleNamespace(
                returncode=0,
                stdout="node\t" + (cwd_b if args[3] == "codex-b" else cwd_a) + "\t/dev/pts/25\n",
            )
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm, "_detect_agent_type_on_tty", lambda tty: "codex")
    _clear_discover_cache()

    sessions = {s["sessionId"]: s for s in sm.discover_codex_sessions(force_refresh=True)}

    assert sessions[sid_a]["inTmux"] is None
    assert sessions[sid_b]["inTmux"] is None


def test_codex_discovery_excludes_subagents_before_tmux_matching(tmp_path, monkeypatch):
    main_sid = "12345678-1234-1234-1234-123456789abc"
    subagent_sid = "22345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project").mkdir()

    def write_session(name, sid, source, message_count):
        lines = [json.dumps({
            "type": "session_meta",
            "payload": {
                "id": sid,
                "cwd": cwd,
                "timestamp": "2026-07-22T00:00:00Z",
                "source": source,
            },
        })]
        lines.extend(
            json.dumps({
                "timestamp": f"2026-07-22T00:00:{i:02d}Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": f"message {i}"},
            })
            for i in range(message_count)
        )
        (sessions_root / name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    write_session("main.jsonl", main_sid, "cli", 2)
    write_session(
        "subagent.jsonl",
        subagent_sid,
        {"subagent": {"thread_spawn": {"parent_thread_id": main_sid}}},
        12,
    )

    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(sessions_root)])
    monkeypatch.setattr(sm, "_is_codex_session_alive", lambda path: False)
    monkeypatch.setattr(
        sm.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    _clear_discover_cache()

    sessions = sm.discover_codex_sessions(force_refresh=True)

    assert [session["sessionId"] for session in sessions] == [main_sid]


def test_codex_discovery_preserves_native_fork_lineage(tmp_path, monkeypatch):
    parent_sid = "12345678-1234-1234-1234-123456789abc"
    child_sid = "22345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (sessions_root / "fork.jsonl").write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {
                "id": child_sid,
                "forked_from_id": parent_sid,
                "cwd": cwd,
                "timestamp": "2026-08-06T12:12:23Z",
            },
        }) + "\n" +
        json.dumps({
            "timestamp": "2026-08-06T12:12:24Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "forked task"},
        }) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(sessions_root)])
    monkeypatch.setattr(
        sm.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    _clear_discover_cache()

    session = next(item for item in sm.discover_codex_sessions(force_refresh=True) if item["sessionId"] == child_sid)

    assert session["forkParentSessionId"] == parent_sid


def test_codex_jsonl_without_tmux_is_history_only_even_if_cwd_has_live_process(tmp_path, monkeypatch):
    sid = "12345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project").mkdir()
    (sessions_root / "old.jsonl").write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": cwd, "timestamp": "2026-07-22T00:00:00Z"},
        }) + "\n" +
        json.dumps({
            "timestamp": "2026-07-22T00:10:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "old task"},
        }) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(sessions_root)])
    monkeypatch.setattr(sm, "_is_codex_session_alive", lambda path: True)
    monkeypatch.setattr(
        sm.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
    )
    _clear_discover_cache()

    sessions = sm.discover_codex_sessions(force_refresh=True)

    assert len(sessions) == 1
    assert sessions[0]["sessionId"] == sid
    assert sessions[0]["inTmux"] is None
    assert sessions[0]["alive"] is False
    assert sessions[0]["status"] == "history_only"


def test_codex_prompt_and_tool_output_do_not_establish_a_thread_identity(tmp_path, monkeypatch):
    sid_current = "12345678-1234-1234-1234-123456789abc"
    sid_old = "22345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project").mkdir()

    def write_codex_jsonl(name, sid, timestamp, user_message):
        path = sessions_root / name
        path.write_text(
            json.dumps({
                "type": "session_meta",
                "payload": {"id": sid, "cwd": cwd, "timestamp": timestamp},
            }) + "\n" +
            json.dumps({
                "timestamp": "2026-06-17T00:10:00Z",
                "type": "event_msg",
                "payload": {"type": "user_message", "message": user_message},
            }) + "\n",
            encoding="utf-8",
        )

    write_codex_jsonl("current.jsonl", sid_current, "2026-06-17T00:00:00Z", "检查一下")
    write_codex_jsonl("old.jsonl", sid_old, "2026-06-17T01:00:00Z", "能看到哪些用户占大头么？")
    monkeypatch.setattr(sm, "CODEX_SESSIONS_DIR", str(sessions_root))

    def fake_run(args, **kwargs):
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(returncode=0, stdout="moss\t1781660000\ngoosip\t1781667600\n")
        if args[:3] == ["tmux", "show-environment", "-t"]:
            return SimpleNamespace(returncode=1, stdout="")
        if args[:3] == ["tmux", "list-panes", "-t"]:
            return SimpleNamespace(returncode=0, stdout=f"node\t{cwd}\t/dev/pts/25\n")
        if args[:3] == ["tmux", "capture-pane", "-pt"]:
            if args[3] == "moss":
                return SimpleNamespace(
                    returncode=0,
                    stdout="tool output mentions 能看到哪些用户占大头么？\n\n› 检查一下\n",
                )
            if args[3] == "goosip":
                return SimpleNamespace(returncode=0, stdout="› Summarize recent commits\n")
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm, "_detect_agent_type_on_tty", lambda tty: "codex")
    _clear_discover_cache()

    sessions = {s["sessionId"]: s for s in sm.discover_codex_sessions(force_refresh=True)}

    # A prompt such as "检查一下" can recur in unrelated threads. Neither it
    # nor a message quoted in tool output proves which UUID the pane owns.
    assert sessions[sid_current]["inTmux"] is None
    assert sessions[sid_old]["inTmux"] is None


def test_codex_discovery_does_not_treat_resume_marker_as_live_identity(tmp_path, monkeypatch):
    sid = "32345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project").mkdir()
    (sessions_root / "legacy.jsonl").write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": cwd, "timestamp": "2026-01-01T00:00:00Z"},
        }) + "\n" +
        json.dumps({
            "timestamp": "2026-01-01T00:10:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "old prompt"},
        }) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(sessions_root)])

    def fake_run(args, **kwargs):
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(returncode=0, stdout="resumed-rio\t1785980000\t1785980100\n")
        if args[:4] == ["tmux", "show-environment", "-t", "resumed-rio"]:
            if args[4] == "CC_AGENT_TYPE":
                return SimpleNamespace(returncode=0, stdout="CC_AGENT_TYPE=codex\n")
            if args[4] == "MOSS_RESUME_SESSION_ID":
                return SimpleNamespace(returncode=0, stdout=f"MOSS_RESUME_SESSION_ID={sid}\n")
        if args[:3] == ["tmux", "list-panes", "-t"]:
            return SimpleNamespace(returncode=0, stdout=f"bash\t{cwd}\t/dev/pts/25\t123\n")
        if args and args[0] == "pgrep":
            return SimpleNamespace(returncode=1, stdout="")
        if args[:3] == ["tmux", "capture-pane", "-pt"]:
            return SimpleNamespace(returncode=0, stdout="› Summarize recent commits\n")
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm, "_detect_agent_type_on_tty", lambda _tty: "codex")
    _clear_discover_cache()

    sessions = {item["sessionId"]: item for item in sm.discover_codex_sessions(force_refresh=True)}

    assert sessions[sid]["inTmux"] is None
    assert sessions[sid]["alive"] is False
    assert sm.discover_codex_sessions._unmapped_targets == {"resumed-rio": cwd}


def test_codex_discovery_ignores_stale_manual_resume_command_line(tmp_path, monkeypatch):
    sid = "32345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project").mkdir()
    (sessions_root / "legacy.jsonl").write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": cwd, "timestamp": "2026-01-01T00:00:00Z"},
        }) + "\n" +
        json.dumps({
            "timestamp": "2026-01-01T00:10:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "old prompt"},
        }) + "\n",
        encoding="utf-8",
    )
    calls = []
    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(sessions_root)])
    monkeypatch.setattr(sm, "_process_tree_pids", lambda root: [root, 101, 102])
    monkeypatch.setattr(sm.os, "listdir", lambda _path: [])
    monkeypatch.setattr(sm, "_agent_types_by_tty", lambda: {"pts/25": "codex"})

    real_open = open

    def fake_open(path, *args, **kwargs):
        if str(path) == "/proc/101/cmdline":
            return io.BytesIO(b"node\0/root/.nvm/bin/codex\0--yolo\0resume\0" + sid.encode() + b"\0")
        if str(path) == "/proc/102/cmdline":
            return io.BytesIO(b"codex\0--yolo\0")
        return real_open(path, *args, **kwargs)

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(returncode=0, stdout="manual-resume\t1785980000\t1785980100\t\t\t\n")
        if args[:3] == ["tmux", "list-panes", "-a"]:
            return SimpleNamespace(returncode=0, stdout=f"manual-resume\tbash\t{cwd}\t/dev/pts/25\t100\n")
        if args[:3] == ["tmux", "show-environment", "-t"]:
            return SimpleNamespace(returncode=1, stdout="")
        if args[:3] == ["tmux", "set-environment", "-t"]:
            return SimpleNamespace(returncode=0, stdout="")
        if args[:3] == ["tmux", "capture-pane", "-pt"]:
            return SimpleNamespace(returncode=0, stdout="› Summarize recent commits\n")
        raise AssertionError(args)

    monkeypatch.setattr("builtins.open", fake_open)
    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    _clear_discover_cache()

    sessions = {item["sessionId"]: item for item in sm.discover_codex_sessions(force_refresh=True)}

    assert sessions[sid]["inTmux"] is None
    assert sessions[sid]["alive"] is False
    assert sm.discover_codex_sessions._unmapped_targets == {"manual-resume": cwd}
    assert not any(call[:2] == ["tmux", "set-environment"] for call in calls)


def test_codex_discovery_keeps_exited_resume_marker_tmux(tmp_path, monkeypatch):
    sid = "32345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project").mkdir()
    (sessions_root / "legacy.jsonl").write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": cwd, "timestamp": "2026-01-01T00:00:00Z"},
        }) + "\n" +
        json.dumps({
            "timestamp": "2026-01-01T00:10:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "old prompt"},
        }) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(sessions_root)])
    monkeypatch.setattr(sm, "_agent_types_by_tty", lambda: {})

    def fake_run(args, **kwargs):
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(returncode=0, stdout="exited-resume\t1785980000\t1785980100\n")
        if args[:4] == ["tmux", "show-environment", "-t", "exited-resume"]:
            if args[4] == "CC_AGENT_TYPE":
                return SimpleNamespace(returncode=1, stdout="")
            if args[4] == "MOSS_RESUME_SESSION_ID":
                return SimpleNamespace(returncode=0, stdout=f"MOSS_RESUME_SESSION_ID={sid}\n")
        if args[:3] == ["tmux", "list-panes", "-t"]:
            return SimpleNamespace(returncode=0, stdout=f"bash\t{cwd}\t/dev/pts/25\t100\n")
        if args[:3] == ["tmux", "capture-pane", "-pt"]:
            return SimpleNamespace(returncode=0, stdout=f"To continue this session, run codex resume {sid}\n")
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    _clear_discover_cache()

    sessions = {item["sessionId"]: item for item in sm.discover_codex_sessions(force_refresh=True)}

    assert sessions[sid]["inTmux"] == "exited-resume"
    assert sessions[sid]["alive"] is False
    assert sessions[sid]["status"] == "history_only"


def test_codex_discovery_scans_deep_process_tree_fds_and_persists_marker(tmp_path, monkeypatch):
    sid = "42345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project").mkdir()
    (sessions_root / "session.jsonl").write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": cwd, "timestamp": "2026-08-06T00:00:00Z"},
        }) + "\n" +
        json.dumps({
            "timestamp": "2026-08-06T00:01:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "deep process tree"},
        }) + "\n",
        encoding="utf-8",
    )
    rollout_fd = f"/owner/sessions/rollout-a-b-c-d-e-{sid}.jsonl"
    calls = []
    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(sessions_root)])
    monkeypatch.setattr(sm, "_process_tree_pids", lambda root: [root, 101, 102, 103])
    monkeypatch.setattr(sm.os, "listdir", lambda path: ["7"] if path == "/proc/103/fd" else [])
    monkeypatch.setattr(sm.os, "readlink", lambda path: rollout_fd if path == "/proc/103/fd/7" else "")
    monkeypatch.setattr(sm.os.path, "getmtime", lambda _path: 1234.0)
    monkeypatch.setattr(sm, "_detect_agent_type_on_tty", lambda _tty: "codex")

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(returncode=0, stdout="deep-codex\t1785980000\t1785980100\n")
        if args[:3] == ["tmux", "show-environment", "-t"]:
            return SimpleNamespace(returncode=1, stdout="")
        if args[:3] == ["tmux", "list-panes", "-t"]:
            return SimpleNamespace(returncode=0, stdout=f"bash\t{cwd}\t/dev/pts/25\t100\n")
        if args[:3] == ["tmux", "set-environment", "-t"]:
            return SimpleNamespace(returncode=0, stdout="")
        if args[:3] == ["tmux", "capture-pane", "-pt"]:
            return SimpleNamespace(returncode=0, stdout="")
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    _clear_discover_cache()

    session = next(item for item in sm.discover_codex_sessions(force_refresh=True) if item["sessionId"] == sid)

    assert session["inTmux"] == "deep-codex"
    assert session["alive"] is True
    assert ["tmux", "set-environment", "-t", "deep-codex", "MOSS_RESUME_SESSION_ID", sid] in calls


def test_prepare_codex_owner_history_syncs_thread_index(tmp_path, monkeypatch):
    sid = "42345678-1234-1234-1234-123456789abc"
    global_home = tmp_path / "codex"
    owner_home = tmp_path / ".moss" / "agent_homes" / "user_alice" / "codex"
    source = global_home / "sessions" / "2026" / "08" / "14" / f"rollout-{sid}.jsonl"
    source.parent.mkdir(parents=True)
    owner_home.mkdir(parents=True)
    source.write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": "/work/project", "timestamp": "2026-08-14T00:00:00Z"},
        }) + "\n",
        encoding="utf-8",
    )
    for home in (global_home, owner_home):
        conn = sqlite3.connect(home / "state_5.sqlite")
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, "
            "updated_at INTEGER, cwd TEXT, title TEXT, model TEXT, model_provider TEXT, archived INTEGER)"
        )
        conn.commit()
        conn.close()
    conn = sqlite3.connect(global_home / "state_5.sqlite")
    conn.execute(
        "INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,0)",
        (sid, str(source), 1786638906, 1786639273, "/work/project", "old title", "deepseek-v4-flash", "ebill"),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(sm, "owner_harness_home", lambda owner, harness: str(owner_home))

    result = sm.prepare_codex_owner_history(sid, {"jsonlPath": str(source)}, "user:alice")

    target = owner_home / "sessions" / "2026" / "08" / "14" / f"rollout-{sid}.jsonl"
    assert result["success"] is True
    assert result["linked"] is False
    assert result["materialized"] is True
    assert result["threadSync"]["action"] == "inserted"
    assert target.exists()
    assert not target.is_symlink()
    assert target.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")
    conn = sqlite3.connect(owner_home / "state_5.sqlite")
    row = conn.execute("SELECT rollout_path, model, model_provider FROM threads WHERE id = ?", (sid,)).fetchone()
    conn.close()
    assert row == (str(target), "deepseek-v4-flash", "ebill")


def test_prepare_codex_owner_history_repairs_owner_scoped_thread_index(tmp_path, monkeypatch):
    sid = "52345678-1234-1234-1234-123456789abc"
    owner_home = tmp_path / ".moss" / "agent_homes" / "user_alice" / "codex"
    source = owner_home / "sessions" / "2026" / "08" / "14" / f"rollout-{sid}.jsonl"
    stale = owner_home / "sessions" / "2026" / "08" / "13" / f"rollout-{sid}.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": "/work/project", "timestamp": "2026-08-14T00:00:00Z"},
        }) + "\n",
        encoding="utf-8",
    )
    conn = sqlite3.connect(owner_home / "state_5.sqlite")
    conn.execute(
        "CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, "
        "updated_at INTEGER, cwd TEXT, title TEXT, model TEXT, model_provider TEXT, archived INTEGER)"
    )
    conn.execute(
        "INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,1)",
        (sid, str(stale), 1786638906, 1786639273, "/work/project", "old title", "gpt-5.5", "ebill"),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(sm, "owner_harness_home", lambda owner, harness: str(owner_home))

    result = sm.prepare_codex_owner_history(sid, {"jsonlPath": str(source)}, "user:alice")

    assert result["success"] is True
    assert result["linked"] is False
    assert result["threadSync"]["action"] == "updated-existing-row"
    conn = sqlite3.connect(owner_home / "state_5.sqlite")
    row = conn.execute("SELECT rollout_path, archived FROM threads WHERE id = ?", (sid,)).fetchone()
    conn.close()
    assert row == (str(source), 0)


def test_prepare_codex_owner_history_indexes_owner_rollout_without_source_row(tmp_path, monkeypatch):
    sid = "62345678-1234-1234-1234-123456789abc"
    owner_home = tmp_path / ".moss" / "agent_homes" / "user_alice" / "codex"
    source = owner_home / "sessions" / "2026" / "08" / "14" / f"rollout-{sid}.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": "/work/project", "model": "gpt-5.5"},
        }) + "\n" + json.dumps({
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "hello fork"},
        }) + "\n",
        encoding="utf-8",
    )
    conn = sqlite3.connect(owner_home / "state_5.sqlite")
    conn.execute(
        "CREATE TABLE threads ("
        "id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL, "
        "updated_at INTEGER NOT NULL, source TEXT NOT NULL, model_provider TEXT NOT NULL, "
        "cwd TEXT NOT NULL, title TEXT NOT NULL, sandbox_policy TEXT NOT NULL, "
        "approval_mode TEXT NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0, "
        "has_user_event INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0, "
        "cli_version TEXT NOT NULL DEFAULT '', first_user_message TEXT NOT NULL DEFAULT '', "
        "memory_mode TEXT NOT NULL DEFAULT 'enabled', model TEXT, preview TEXT NOT NULL DEFAULT '', "
        "recency_at INTEGER NOT NULL DEFAULT 0, recency_at_ms INTEGER NOT NULL DEFAULT 0, "
        "history_mode TEXT NOT NULL DEFAULT 'legacy')"
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(sm, "owner_harness_home", lambda owner, harness: str(owner_home))
    monkeypatch.setattr(sm, "_codex_cli_version_for_thread_row", lambda: "0.144.6")

    result = sm.prepare_codex_owner_history(sid, {"jsonlPath": str(source)}, "user:alice")

    assert result["success"] is True
    assert result["threadSync"]["action"] == "inserted"
    conn = sqlite3.connect(owner_home / "state_5.sqlite")
    row = conn.execute(
        "SELECT rollout_path, cwd, model, first_user_message, cli_version FROM threads WHERE id = ?",
        (sid,),
    ).fetchone()
    conn.close()
    assert row == (str(source), "/work/project", "gpt-5.5", "hello fork", "0.144.6")


def test_codex_discovery_replaces_stale_tmux_marker_when_pane_starts_new_agent(tmp_path, monkeypatch):
    old_sid = "42345678-1234-1234-1234-123456789abc"
    new_sid = "52345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project").mkdir()

    def write_session(name, sid, timestamp):
        path = sessions_root / name
        path.write_text(json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": cwd, "timestamp": timestamp},
        }) + "\n" + json.dumps({
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {"type": "user_message", "message": f"message for {sid}"},
        }) + "\n", encoding="utf-8")
        return path

    write_session("old.jsonl", old_sid, "2026-08-01T00:00:00Z")
    new_rollout = write_session(
        f"rollout-2026-08-09T00-00-00-{new_sid}.jsonl",
        new_sid,
        "2026-08-09T00:00:00Z",
    )
    calls = []
    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(sessions_root)])
    monkeypatch.setattr(sm, "_agent_types_by_tty", lambda: {})
    monkeypatch.setattr(sm, "_process_tree_pids", lambda root: [root, 101])
    monkeypatch.setattr(sm.os, "listdir", lambda path: ["7"] if path == "/proc/101/fd" else [])
    monkeypatch.setattr(sm.os, "readlink", lambda path: str(new_rollout) if path == "/proc/101/fd/7" else "")

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(
                returncode=0,
                stdout=f"reused-pane\t1786200000\t1786200300\tcodex\t{old_sid}\n",
            )
        if args[:3] == ["tmux", "list-panes", "-a"]:
            return SimpleNamespace(
                returncode=0,
                stdout=f"reused-pane\tcodex\t{cwd}\t/dev/pts/25\t100\n",
            )
        if args[:3] == ["tmux", "set-environment", "-t"]:
            return SimpleNamespace(returncode=0, stdout="")
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    _clear_discover_cache()

    sessions = {item["sessionId"]: item for item in sm.discover_codex_sessions(force_refresh=True)}

    assert sessions[new_sid]["inTmux"] == "reused-pane"
    assert sessions[new_sid]["alive"] is True
    assert sessions[old_sid]["inTmux"] is None
    assert sessions[old_sid]["alive"] is False
    assert ["tmux", "set-environment", "-t", "reused-pane", "MOSS_RESUME_SESSION_ID", new_sid] in calls


def test_codex_discovery_does_not_assign_unmatched_fresh_same_cwd_rollout(tmp_path, monkeypatch):
    sid = "52345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "project")
    sessions_root = tmp_path / "codex" / "sessions"
    sessions_root.mkdir(parents=True)
    (tmp_path / "project").mkdir()
    (sessions_root / "recent.jsonl").write_text(
        json.dumps({
            "type": "session_meta",
            "payload": {"id": sid, "cwd": cwd, "timestamp": "1970-01-01T00:15:00Z"},
        }) + "\n" +
        json.dumps({
            "timestamp": "1970-01-01T00:15:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "not visible in the pane"},
        }) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sm, "_codex_session_dirs", lambda: [str(sessions_root)])
    monkeypatch.setattr(sm.time, "time", lambda: 1000.0)
    monkeypatch.setattr(sm, "_process_tree_pids", lambda _root: [])
    monkeypatch.setattr(sm, "_detect_agent_type_on_tty", lambda _tty: "codex")

    def fake_run(args, **kwargs):
        if args[:3] == ["tmux", "list-sessions", "-F"]:
            return SimpleNamespace(returncode=0, stdout="fresh-shell\t1000\t1000\n")
        if args[:3] == ["tmux", "show-environment", "-t"]:
            return SimpleNamespace(returncode=1, stdout="")
        if args[:3] == ["tmux", "list-panes", "-t"]:
            return SimpleNamespace(returncode=0, stdout=f"bash\t{cwd}\t/dev/pts/26\t200\n")
        if args[:3] == ["tmux", "capture-pane", "-pt"]:
            return SimpleNamespace(returncode=0, stdout="")
        raise AssertionError(args)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    _clear_discover_cache()

    session = next(item for item in sm.discover_codex_sessions(force_refresh=True) if item["sessionId"] == sid)

    assert session["inTmux"] is None
    assert session["alive"] is False


def test_create_codex_session_does_not_block_on_auto_trust(tmp_path, monkeypatch):
    calls = []
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["tmux", "display-message", "-p"]:
            return SimpleNamespace(returncode=0, stdout="bash\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sm.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("tmux", "codex") else None)
    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(sm, "_ensure_codex_project_trusted", lambda _work_dir, _codex_home=None: None)

    def fail_sync_auto_trust(_name):
        raise AssertionError("Codex prompt cleanup must run asynchronously")

    monkeypatch.setattr(sm, "_auto_trust_codex", fail_sync_auto_trust)
    monkeypatch.setattr(sm, "_auto_trust_codex_async", lambda name: calls.append(["async-auto-trust", name]))

    result = sm.create_tmux_session("codex-fast", str(work_dir), agent_type="codex", dangerous=True)

    assert result["success"] is True
    assert ["async-auto-trust", "codex-fast"] in calls


def test_create_codex_session_resumes_persisted_uuid_through_owner_launcher(tmp_path, monkeypatch):
    calls = []
    launchers = []
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sid = "12345678-1234-1234-1234-123456789abc"

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["tmux", "display-message", "-p"]:
            return SimpleNamespace(returncode=0, stdout="bash\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sm.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("tmux", "codex") else None)
    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(sm, "_ensure_codex_project_trusted", lambda _work_dir, _codex_home=None: None)
    monkeypatch.setattr(sm, "_auto_trust_codex_async", lambda _name: None)
    monkeypatch.setattr(sm, "_write_tmux_launcher", lambda name, setup, cmd: launchers.append((name, setup, cmd)) or "/tmp/codex-resume.sh")

    result = sm.create_tmux_session(
        "codex-resume",
        str(work_dir),
        resume_session_id=sid,
        agent_type="codex",
        dangerous=True,
    )

    assert result["success"] is True
    assert f"resume '{sid}'" in launchers[0][2]
    assert any(
        call[:5] == ["tmux", "set-environment", "-t", "codex-resume", "MOSS_RESUME_SESSION_ID"]
        and call[5] == sid
        for call in calls
    )
    assert any("bash '/tmp/codex-resume.sh'" in " ".join(call) for call in calls if call[:2] == ["tmux", "send-keys"])


def test_create_sessions_emit_native_fork_commands(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    launchers = []

    def fake_run(args, **kwargs):
        if args[:3] == ["tmux", "display-message", "-p"]:
            return SimpleNamespace(returncode=0, stdout="bash\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sm.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(moss_paths, "find_claude_bin", lambda: "/usr/bin/claude")
    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(sm, "launch_env", lambda *_args: {})
    monkeypatch.setattr(sm, "_ensure_codex_project_trusted", lambda *_args: None)
    monkeypatch.setattr(sm, "_auto_trust_codex_async", lambda _name: None)
    monkeypatch.setattr(sm, "_write_tmux_launcher", lambda name, setup, cmd: launchers.append((name, setup, cmd)) or f"/tmp/{name}.sh")

    cases = [
        ("claude", "11111111-1111-1111-1111-111111111111", "--resume '11111111-1111-1111-1111-111111111111' --fork-session"),
        ("codex", "22222222-2222-2222-2222-222222222222", "fork '22222222-2222-2222-2222-222222222222'"),
    ]
    for index, (harness, source, expected) in enumerate(cases):
        result = sm.create_tmux_session(
            f"fork-{harness}-{index}", str(work_dir), agent_type=harness,
            fork_session_id=source,
        )
        assert result["success"] is True
        assert expected in launchers[-1][2]
        assert any(f"export MOSS_FORKED_FROM='{source}'" in part for part in launchers[-1][1])
        assert any(f"export MOSS_FORK_PARENT_SESSION_ID='{source}'" in part for part in launchers[-1][1])
        assert result["forkParentSessionId"] == source


def test_dedupe_codex_sessions_prefers_original_rollout(tmp_path):
    original = tmp_path / "global" / "sessions" / "rollout.jsonl"
    linked = tmp_path / "owner" / "sessions" / "rollout.jsonl"
    original.parent.mkdir(parents=True)
    linked.parent.mkdir(parents=True)
    original.write_text("{}\n")
    linked.symlink_to(original)
    sid = "cccccccc-cccc-cccc-cccc-cccccccccccc"

    result = sm._dedupe_codex_sessions([
        {"sessionId": sid, "jsonlPath": str(linked)},
        {"sessionId": sid, "jsonlPath": str(original)},
    ])

    assert result == [{"sessionId": sid, "jsonlPath": str(original)}]


def test_dedupe_codex_sessions_prefers_isolated_live_rollout(tmp_path):
    global_path = tmp_path / "codex" / "sessions" / "rollout.jsonl"
    isolated_path = tmp_path / ".moss" / "agent_homes" / "user_x" / "codex" / "sessions" / "rollout.jsonl"
    global_path.parent.mkdir(parents=True)
    isolated_path.parent.mkdir(parents=True)
    global_path.write_text("{}\n")
    isolated_path.write_text("{}\n")
    old_mtime = 1786500000
    new_mtime = 1786550000
    os.utime(global_path, (old_mtime, old_mtime))
    os.utime(isolated_path, (new_mtime, new_mtime))
    sid = "dddddddd-dddd-dddd-dddd-dddddddddddd"

    # The stale global rollout is scanned first; the live owner copy must win.
    result = sm._dedupe_codex_sessions([
        {"sessionId": sid, "jsonlPath": str(global_path)},
        {"sessionId": sid, "jsonlPath": str(isolated_path)},
    ])

    assert result == [{"sessionId": sid, "jsonlPath": str(isolated_path)}]


def test_append_codex_threads_reads_all_homes_and_prefers_newest_model(tmp_path, monkeypatch):
    global_home = tmp_path / "codex"
    isolated_home = tmp_path / ".moss" / "agent_homes" / "user_x" / "codex"
    for home in (global_home, isolated_home):
        home.mkdir(parents=True)
        conn = sqlite3.connect(home / "state_5.sqlite")
        conn.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, created_at INTEGER, updated_at INTEGER, "
            "cwd TEXT, title TEXT, first_user_message TEXT, tokens_used INTEGER, "
            "rollout_path TEXT, model TEXT, model_provider TEXT, archived INTEGER)"
        )
        conn.commit()
        conn.close()
    sid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    conn = sqlite3.connect(global_home / "state_5.sqlite")
    conn.execute(
        "INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,0)",
        (sid, 1786500000, 1786500100, "/work", "t", "hi", 100, "", "gpt-5.6-sol", "ebill"),
    )
    conn.commit()
    conn.close()
    conn = sqlite3.connect(isolated_home / "state_5.sqlite")
    conn.execute(
        "INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,0)",
        (sid, 1786500000, 1786550000, "/work", "t", "hi", 100, "", "deepseek-v4-flash", "ebill"),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(sm, "_candidate_codex_homes", lambda: [str(global_home), str(isolated_home)])

    sessions = []
    sm._append_codex_threads(sessions, time.time())

    assert len(sessions) == 1
    assert sessions[0]["sessionId"] == sid
    assert sessions[0]["model"] == "deepseek-v4-flash"
    models = sm._codex_thread_models()
    assert models[sid] == "deepseek-v4-flash"


def test_candidate_codex_homes_orders_live_homes_before_global(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CODEX_CONFIG_DIR", raising=False)
    monkeypatch.setattr(sm, "CODEX_SESSIONS_DIR", str(tmp_path / ".codex" / "sessions"))
    isolated = tmp_path / ".moss" / "agent_homes" / "user_x" / "codex"
    real_glob = sm.glob.glob

    def fake_glob(pattern, *args, **kwargs):
        if pattern.startswith("/proc/"):
            return ["/proc/424242"]
        return real_glob(pattern, *args, **kwargs)

    monkeypatch.setattr(sm.glob, "glob", fake_glob)
    real_open = open

    def fake_open(path, *args, **kwargs):
        if str(path) == "/proc/424242/cmdline":
            return io.BytesIO(b"codex")
        if str(path) == "/proc/424242/environ":
            return io.BytesIO(f"CODEX_HOME={isolated}\0HOME={isolated}\0".encode())
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)

    homes = sm._candidate_codex_homes()

    assert homes[0] == str(isolated)
    assert str(tmp_path / ".codex") in homes
    assert homes.index(str(isolated)) < homes.index(str(tmp_path / ".codex"))


def test_codex_tail_info_caches_unchanged_rollout_and_invalidates_on_append(tmp_path, monkeypatch):
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(
        json.dumps({
            "timestamp": "2026-08-06T00:00:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "first"},
        }) + "\n",
        encoding="utf-8",
    )
    sm._CODEX_TAIL_CACHE.clear()
    real_open = open
    reads = []

    def counting_open(path, *args, **kwargs):
        if str(path) == str(rollout):
            reads.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", counting_open)

    first = sm._codex_tail_info(str(rollout))
    second = sm._codex_tail_info(str(rollout))
    with real_open(rollout, "a", encoding="utf-8") as output:
        output.write(json.dumps({
            "timestamp": "2026-08-06T00:01:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "second"},
        }) + "\n")
    third = sm._codex_tail_info(str(rollout))

    assert first == second
    assert first[0] == 1
    assert third[0] == 2
    assert third[1] == "second"
    assert reads == [str(rollout), str(rollout)]


def test_codex_history_surfaces_task_error(tmp_path):
    rollout = tmp_path / "rollout-error.jsonl"
    rollout.write_text(json.dumps({
        "timestamp": "2026-01-01T00:00:00Z",
        "type": "event_msg",
        "payload": {"type": "task_complete", "error": {"message": "401 revoked sk-secret"}},
    }) + "\n")

    messages = sm.parse_codex_history(str(rollout))

    assert messages[0]["role"] == "assistant"
    assert messages[0]["error"] is True
    assert "401 revoked" in messages[0]["parts"][0]["text"]
    assert "sk-secret" not in messages[0]["parts"][0]["text"]


def test_codex_history_offset_pages_reach_the_earliest_message(tmp_path):
    rollout = tmp_path / "rollout-history.jsonl"
    rollout.write_text("".join(
        json.dumps({
            "timestamp": f"2026-08-06T00:{index // 60:02d}:{index % 60:02d}Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": f"message-{index:03d}"},
        }) + "\n"
        for index in range(320)
    ), encoding="utf-8")

    latest = sm.parse_codex_history(str(rollout), limit=150, offset=0)
    earlier = sm.parse_codex_history(str(rollout), limit=150, offset=150)
    earliest = sm.parse_codex_history(str(rollout), limit=150, offset=300)

    assert [message["content"] for message in latest] == [f"message-{index:03d}" for index in range(170, 320)]
    assert [message["content"] for message in earlier] == [f"message-{index:03d}" for index in range(20, 170)]
    assert [message["content"] for message in earliest] == [f"message-{index:03d}" for index in range(20)]


def test_codex_deep_history_reuses_byte_offset_index_and_invalidates_on_append(tmp_path, monkeypatch):
    rollout = tmp_path / "large-rollout.jsonl"
    filler = "x" * 6000
    rollout.write_text("".join(
        json.dumps({
            "timestamp": f"2026-08-06T00:{index // 60:02d}:{index % 60:02d}Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": f"message-{index:03d}-{filler}"},
        }) + "\n"
        for index in range(220)
    ), encoding="utf-8")
    sm._CODEX_MESSAGE_OFFSETS_CACHE.clear()
    monkeypatch.setattr(sm, "CODEX_HISTORY_TAIL_MAX_BYTES", 100_000)

    page = sm.parse_codex_history(str(rollout), limit=50, offset=150)
    cached_offsets = sm._codex_history_message_offsets(str(rollout))
    same_offsets = sm._codex_history_message_offsets(str(rollout))
    with rollout.open("a", encoding="utf-8") as output:
        output.write(json.dumps({
            "timestamp": "2026-08-06T01:00:00Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "message-220"},
        }) + "\n")
    changed_offsets = sm._codex_history_message_offsets(str(rollout))

    assert page[0]["content"].startswith("message-020-")
    assert page[-1]["content"].startswith("message-069-")
    assert cached_offsets is same_offsets
    assert len(cached_offsets) == 220
    assert len(changed_offsets) == 221
    assert changed_offsets is not cached_offsets


def test_detect_agent_type_on_tty_identifies_grok(monkeypatch):
    monkeypatch.setattr(sm, "_tmux_pane_roots_by_tty", lambda: {"pts/26": [100], "/dev/pts/26": [100]})
    monkeypatch.setattr(sm, "_agent_type_from_process_tree", lambda pid: "grok" if pid == 100 else None)

    assert sm._detect_agent_type_on_tty("/dev/pts/26") == "grok"


def test_create_hermes_session_requires_cli(tmp_path, monkeypatch):
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    monkeypatch.setattr(sm, "_find_hermes_cli_command", lambda: None)
    monkeypatch.setattr(sm.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)

    result = sm.create_tmux_session("hermes-missing", str(work_dir), agent_type="hermes", dangerous=True)

    assert result["success"] is False
    assert "Hermes CLI (hermes) not found" in result["error"]


def test_create_hermes_session_uses_hermes_cli(tmp_path, monkeypatch):
    calls = []
    launchers = []
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    fake_bin = tmp_path / "hermes"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["tmux", "display-message", "-p"]:
            return SimpleNamespace(returncode=0, stdout="bash\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sm, "_find_hermes_cli_command", lambda: str(fake_bin))
    monkeypatch.setattr(sm.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(sm, "_write_tmux_launcher", lambda name, setup, cmd: launchers.append((name, setup, cmd)) or "/tmp/hermes-fast.sh")

    result = sm.create_tmux_session(
        "hermes-fast",
        str(work_dir),
        resume_session_id="local-abc123",
        agent_type="hermes",
        dangerous=True,
        initial_prompt="hello hermes",
    )

    assert result["success"] is True
    assert result["agentType"] == "hermes"
    assert str(fake_bin) in launchers[0][2]
    assert "chat --accept-hooks" in launchers[0][2]
    assert "--resume 'local-abc123'" in launchers[0][2]
    assert "--yolo" in launchers[0][2]
    assert "-q 'hello hermes'" in launchers[0][2]
    send_key_commands = [" ".join(call) for call in calls if call[:2] == ["tmux", "send-keys"]]
    assert any("bash '/tmp/hermes-fast.sh'" in cmd for cmd in send_key_commands)


def test_detect_hermes_from_process_tree(monkeypatch):
    monkeypatch.setattr(sm, "_tmux_pane_roots_by_tty", lambda: {"pts/42": [100], "/dev/pts/42": [100]})
    monkeypatch.setattr(sm, "_agent_type_from_process_tree", lambda pid: "hermes" if pid == 100 else None)

    assert sm._detect_agent_type_on_tty("/dev/pts/42") == "hermes"


def test_create_claude_owner_session_does_not_forward_parent_auth_token(tmp_path, monkeypatch):
    calls = []
    launchers = []
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:3] == ["tmux", "display-message", "-p"]:
            return SimpleNamespace(returncode=0, stdout="bash\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "parent-token")
    monkeypatch.setattr(sm.shutil, "which", lambda name: "/usr/bin/tmux" if name == "tmux" else None)
    import moss.paths as paths
    monkeypatch.setattr(paths, "find_claude_bin", lambda: "/usr/bin/claude")
    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(sm, "_auto_trust_workspace", lambda _name: None)
    claude_home = tmp_path / "owner-claude"
    claude_home.mkdir()
    managed_mcp = claude_home / "moss-managed-mcp.json"
    managed_mcp.write_text('{"mcpServers": {}}')
    monkeypatch.setattr(sm, "launch_env", lambda owner, harness, cwd: {
        "CLAUDE_CONFIG_DIR": str(claude_home),
        "ANTHROPIC_CONFIG_DIR": str(claude_home),
        "ANTHROPIC_BASE_URL": "https://owner.example",
        "ANTHROPIC_MODEL": "claude-opus-5-5[1m]",
    })
    monkeypatch.setattr(sm, "_write_tmux_launcher", lambda name, setup, cmd: launchers.append((name, setup, cmd)) or "/tmp/claude-owner.sh")

    result = sm.create_tmux_session(
        "claude-owner",
        str(work_dir),
        agent_type="claude",
        dangerous=True,
        owner_user_id="user:alice",
        owner_username="alice",
    )

    assert result["success"] is True
    set_env_commands = [call for call in calls if call[:2] == ["tmux", "set-environment"]]
    assert ["tmux", "set-environment", "-t", "claude-owner", "ANTHROPIC_AUTH_TOKEN", "parent-token"] not in set_env_commands
    assert ["tmux", "set-environment", "-t", "claude-owner", "CLAUDE_CONFIG_DIR", str(claude_home)] in set_env_commands
    setup = "\n".join(launchers[0][1])
    command = launchers[0][2]
    assert "ANTHROPIC_AUTH_TOKEN" not in setup
    assert f"export CLAUDE_CONFIG_DIR='{claude_home}'" in setup
    assert f"--strict-mcp-config --mcp-config '{managed_mcp}'" in command
    assert "--model 'claude-opus-5-5[1m]'" in command
    assert "&& '/usr/bin/claude'" in command
    assert "command claude" not in command


def test_discover_live_claude_model_falls_back_to_process_env_when_tail_has_only_tool_output(tmp_path, monkeypatch):
    """Long tool output must not make the UI fall back to a stale owner model."""
    sid = "12345678-1234-1234-1234-123456789abc"
    cwd = str(tmp_path / "repo")
    project_dir = tmp_path / "projects"
    jsonl_dir = project_dir / sm.cwd_to_slug(cwd)
    session_dir = tmp_path / "sessions"
    jsonl_dir.mkdir(parents=True)
    session_dir.mkdir()
    pid = 4242
    (session_dir / f"{pid}.json").write_text(json.dumps({
        "sessionId": sid, "pid": pid, "cwd": cwd, "startedAt": 100,
    }), encoding="utf-8")
    # The assistant model exists in the file but is outside the 32KB tail scan.
    (jsonl_dir / f"{sid}.jsonl").write_text(
        json.dumps({"type": "assistant", "timestamp": "2026-10-09T12:00:00Z",
                    "message": {"model": "claude-opus-5-5", "content": []}}) + "\n" +
        json.dumps({"type": "user", "timestamp": "2026-10-09T12:01:00Z",
                    "message": {"content": "x" * 40000}}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(sm, "get_session_dirs", lambda: [str(session_dir)])
    monkeypatch.setattr(sm, "get_projects_dirs", lambda: [str(project_dir)])
    monkeypatch.setattr(sm, "get_claude_config_dirs", lambda: [])
    monkeypatch.setattr(sm, "_discover_from_running_processes", lambda candidates: None)
    monkeypatch.setattr(sm, "_read_authoritative_pane_sessions", lambda _ttys: [])
    monkeypatch.setattr(sm, "_collect_tmux_info", lambda: (set(), {}, {}))
    monkeypatch.setattr(sm, "is_pid_alive", lambda candidate: candidate == pid)
    monkeypatch.setattr(sm, "_process_env_value", lambda candidate, key:
                        "claude-opus-5-5" if candidate == pid and key == "ANTHROPIC_MODEL" else "")
    _clear_discover_cache()

    sessions = sm.discover_sessions()

    assert sessions[0]["model"] == "claude-opus-5-5"


def _continuation_env(tmp_path, monkeypatch, files, registry_sid, pid=4242):
    """Registry entry for a live process plus transcripts: {sid: [records]}."""
    cwd = str(tmp_path / "repo")
    project_dir = tmp_path / "projects"
    jsonl_dir = project_dir / sm.cwd_to_slug(cwd)
    session_dir = tmp_path / "sessions"
    jsonl_dir.mkdir(parents=True)
    session_dir.mkdir()
    (session_dir / f"{pid}.json").write_text(json.dumps({
        "sessionId": registry_sid, "pid": pid, "cwd": cwd, "startedAt": 100,
    }), encoding="utf-8")
    for sid, records in files.items():
        (jsonl_dir / f"{sid}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    monkeypatch.setattr(sm, "get_session_dirs", lambda: [str(session_dir)])
    monkeypatch.setattr(sm, "get_projects_dirs", lambda: [str(project_dir)])
    monkeypatch.setattr(sm, "get_claude_config_dirs", lambda: [])
    monkeypatch.setattr(sm, "_discover_from_running_processes", lambda candidates: None)
    monkeypatch.setattr(sm, "_read_authoritative_pane_sessions", lambda _ttys: [])
    monkeypatch.setattr(sm, "_collect_tmux_info", lambda: (set(), {}, {}))
    monkeypatch.setattr(sm, "is_pid_alive", lambda candidate: candidate == pid)
    monkeypatch.setattr(sm, "_process_env_value", lambda candidate, key: "")
    _clear_discover_cache()


def _turn(role, ts, text="x"):
    return {"type": role, "timestamp": ts, "message": {"content": text}}


OLD_SID = "aaaaaaaa-1111-1111-1111-111111111111"
MID_SID = "bbbbbbbb-2222-2222-2222-222222222222"
NEW_SID = "cccccccc-3333-3333-3333-333333333333"


def _continued(from_ts, to_sid):
    return [
        {"type": "permission-mode", "permissionMode": "normal"},
        {"type": "continued-in", "timestamp": from_ts, "continuedInSessionId": to_sid},
    ]


def test_discover_follows_continued_in_to_the_live_transcript(tmp_path, monkeypatch):
    _continuation_env(tmp_path, monkeypatch, {
        OLD_SID: [_turn("user", "2026-10-19T08:00:00Z")] + _continued("2026-10-19T10:53:32Z", NEW_SID),
        NEW_SID: [_turn("user", "2026-10-19T08:00:00Z"), _turn("assistant", "2026-10-19T13:45:51Z", "fresh")],
    }, registry_sid=OLD_SID)

    sessions = sm.discover_sessions()

    assert [s["sessionId"] for s in sessions] == [NEW_SID]
    assert sessions[0]["pid"] == 4242
    assert sessions[0]["alive"] is True
    assert sessions[0]["lastActivity"] == "2026-10-19T13:45:51Z"


def test_discover_follows_a_chain_of_continued_in_markers(tmp_path, monkeypatch):
    _continuation_env(tmp_path, monkeypatch, {
        OLD_SID: [_turn("user", "2026-10-19T08:00:00Z")] + _continued("2026-10-19T09:00:00Z", MID_SID),
        MID_SID: [_turn("user", "2026-10-19T08:00:00Z")] + _continued("2026-10-19T10:00:00Z", NEW_SID),
        NEW_SID: [_turn("user", "2026-10-19T08:00:00Z")],
    }, registry_sid=OLD_SID)

    assert [s["sessionId"] for s in sm.discover_sessions()] == [NEW_SID]


def test_discover_keeps_a_resumed_session_even_if_it_once_continued_elsewhere(tmp_path, monkeypatch):
    # A user/assistant record after the marker means the old transcript is live again.
    _continuation_env(tmp_path, monkeypatch, {
        OLD_SID: [_turn("user", "2026-10-19T08:00:00Z")] + _continued("2026-10-19T09:00:00Z", NEW_SID)
                 + [_turn("assistant", "2026-10-19T11:00:00Z")],
        NEW_SID: [_turn("user", "2026-10-19T08:00:00Z")],
    }, registry_sid=OLD_SID)

    assert [s["sessionId"] for s in sm.discover_sessions()] == [OLD_SID]


def test_discover_keeps_the_old_session_when_the_continuation_transcript_is_missing(tmp_path, monkeypatch):
    _continuation_env(tmp_path, monkeypatch, {
        OLD_SID: [_turn("user", "2026-10-19T08:00:00Z")] + _continued("2026-10-19T09:00:00Z", NEW_SID),
    }, registry_sid=OLD_SID)

    assert [s["sessionId"] for s in sm.discover_sessions()] == [OLD_SID]


def test_discover_ignores_a_continued_in_cycle(tmp_path, monkeypatch):
    _continuation_env(tmp_path, monkeypatch, {
        OLD_SID: [_turn("user", "2026-10-19T08:00:00Z")] + _continued("2026-10-19T09:00:00Z", NEW_SID),
        NEW_SID: [_turn("user", "2026-10-19T08:00:00Z")] + _continued("2026-10-19T10:00:00Z", OLD_SID),
    }, registry_sid=OLD_SID)

    assert len(sm.discover_sessions()) == 1


# ----------------------------------------------------------- input routing

SID_FV = "db4f3000-0000-4000-8000-000000000001"
SID_DBG = "6acb70e0-0000-4000-8000-000000000002"
SID_OLD = "3cd2c434-0000-4000-8000-000000000003"
PANES = {"/dev/pts/10": "cc-fast-verify:0.0", "/dev/pts/11": "cc-debug:0.0", "/dev/pts/12": "cc-ernie:0.0"}
FAKE_TTY = {102: "/dev/pts/11", 101: "/dev/pts/10", 103: "/dev/pts/12"}   # live Claude processes on panes
HEADLESS_PID = 900                                                          # a daemon-hosted job: alive, no terminal


def _routing_env(tmp_path, monkeypatch, entries, cwd="/shared"):
    """Registry files ``entries`` = [(pid, {...fields})]; three Claude panes that all share ``cwd``."""
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    for pid, fields in entries:
        (session_dir / f"{pid}.json").write_text(json.dumps({"pid": pid, "cwd": cwd, **fields}), encoding="utf-8")
    alive = set(FAKE_TTY) | {HEADLESS_PID}
    monkeypatch.setattr(sm, "get_session_dirs", lambda: [str(session_dir)])
    monkeypatch.setattr(sm, "get_projects_dirs", lambda: [str(tmp_path / "projects")])
    monkeypatch.setattr(sm, "is_pid_alive", lambda pid: pid in alive)
    monkeypatch.setattr(sm, "_pid_has_real_tty", lambda pid: FAKE_TTY.get(pid))
    monkeypatch.setattr(sm, "_collect_tmux_info", lambda: (set(PANES), dict(PANES), {}))
    monkeypatch.setattr(sm, "_find_claude_pids_on_ttys", lambda ttys: [(pid, tty) for pid, tty in FAKE_TTY.items()])
    monkeypatch.setattr(sm.os, "readlink", lambda path: cwd if str(path).endswith("/cwd") else (_ for _ in ()).throw(OSError()))


def _write_transcript(tmp_path, sid, records, cwd="/shared"):
    d = tmp_path / "projects" / sm.cwd_to_slug(cwd)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def test_background_job_input_goes_to_its_own_pane_not_the_first_one_with_that_cwd(tmp_path, monkeypatch):
    # The foreground client of a background job keeps the old session id in its registry
    # entry and names the job in parkedJobId; the job's own process has no terminal.
    _routing_env(tmp_path, monkeypatch, [
        (HEADLESS_PID, {"sessionId": SID_FV}),
        (101, {"sessionId": SID_OLD, "parkedJobId": SID_FV[:8]}),
        (102, {"sessionId": SID_DBG}),
        (103, {"sessionId": "bd5f5a8e-0000-4000-8000-000000000004"}),
    ])

    assert sm._find_session_tmux_pane(SID_FV) == ("cc-fast-verify:0.0", 101)
    assert sm._find_session_tmux_pane(SID_DBG) == ("cc-debug:0.0", 102)


def test_continued_session_input_follows_the_stale_registry_entry(tmp_path, monkeypatch):
    _write_transcript(tmp_path, SID_OLD, [{"type": "user", "timestamp": "t", "message": {"content": "x"}},
                                          {"type": "continued-in", "continuedInSessionId": SID_FV}])
    _write_transcript(tmp_path, SID_FV, [{"type": "user", "timestamp": "t", "message": {"content": "x"}}])
    _routing_env(tmp_path, monkeypatch, [(101, {"sessionId": SID_OLD}), (102, {"sessionId": SID_DBG})])

    assert sm._find_session_tmux_pane(SID_FV) == ("cc-fast-verify:0.0", 101)
    assert sm.get_session_metadata(SID_FV)["pid"] == 101


def test_ambiguous_panes_are_refused_instead_of_guessed(tmp_path, monkeypatch):
    # Only a terminal-less process is known for the session and every pane shares its cwd.
    _routing_env(tmp_path, monkeypatch, [(HEADLESS_PID, {"sessionId": SID_FV})])

    assert sm._find_session_tmux_pane(SID_FV) == (None, None)


def test_single_remaining_pane_is_used_when_the_others_belong_to_other_sessions(tmp_path, monkeypatch):
    _routing_env(tmp_path, monkeypatch, [
        (HEADLESS_PID, {"sessionId": SID_FV}),
        (102, {"sessionId": SID_DBG}),
        (103, {"sessionId": "bd5f5a8e-0000-4000-8000-000000000004"}),
    ])

    assert sm._find_session_tmux_pane(SID_FV) == ("cc-fast-verify:0.0", 101)


def test_send_terminal_input_reports_an_error_rather_than_typing_into_a_guessed_pane(tmp_path, monkeypatch):
    _routing_env(tmp_path, monkeypatch, [(HEADLESS_PID, {"sessionId": SID_FV})])
    sent = []
    monkeypatch.setattr(sm, "_tmux_send", lambda pane, text, raw: sent.append(pane) or {"success": True})

    result = sm.send_terminal_input(SID_FV, "hello")

    assert result["success"] is False and sent == []


def test_unknown_registry_without_cwd_matches_only_the_pane_whose_newest_transcript_is_the_session(tmp_path, monkeypatch):
    # Claude >= 2.1 may not write registry files; a unique newest-transcript match is still safe.
    _routing_env(tmp_path, monkeypatch, [], cwd="/shared")
    cwds = {101: "/solo", 102: "/shared", 103: "/shared"}
    monkeypatch.setattr(sm.os, "readlink", lambda path: cwds[int(str(path).split("/")[2])])
    _write_transcript(tmp_path, SID_FV, [{"type": "user", "timestamp": "t", "message": {"content": "x"}}], cwd="/solo")
    _write_transcript(tmp_path, SID_DBG, [{"type": "user", "timestamp": "t", "message": {"content": "x"}}], cwd="/shared")

    assert sm._find_session_tmux_pane(SID_FV) == ("cc-fast-verify:0.0", 101)


def test_shared_cwd_with_the_same_newest_transcript_is_ambiguous(tmp_path, monkeypatch):
    _routing_env(tmp_path, monkeypatch, [], cwd="/shared")
    _write_transcript(tmp_path, SID_FV, [{"type": "user", "timestamp": "t", "message": {"content": "x"}}])

    assert sm._find_session_tmux_pane(SID_FV) == (None, None)
