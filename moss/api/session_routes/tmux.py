"""tmux session and window routes."""

import asyncio
import json
import logging
import os
import shlex
import subprocess
from fastapi import Query, Request
from fastapi.responses import JSONResponse

from ...auth import current_user
from ...ownership import can_read_session, filter_owned, owns_tmux, set_tmux_owner, claim_tmux
from ...sessions.claude_discovery import discover_sessions, kill_session
from ...sessions.tmux_sessions import list_tmux_sessions, kill_tmux_session, capture_tmux_session
from ...sessions.tmux_launch import create_tmux_session
from ...sessions.pane_state import check_tmux_pane_auto_chat_ready
from ...sessions.tmux_input import send_tmux_prompt
from ...services.agents.discovery import get_agent_session, list_tmux_agent_sessions
from ...services.session_lifecycle_audit import audit_lifecycle
from ...agent_secrets import launch_env
from .common import router


@router.get("/api/tmux/sessions")
async def list_tmux(request: Request, force_refresh: bool = Query(default=False)):
    sessions = await asyncio.to_thread(list_tmux_sessions, force_refresh)
    return JSONResponse(filter_owned(sessions, current_user(request), "tmux"))


def _tmux_windows_by_session() -> dict[str, list[dict]]:
    """All tmux windows on the host, keyed by session name, in index order."""
    try:
        result = subprocess.run(
            ["tmux", "list-windows", "-a", "-F",
             "#{session_name}\t#{window_index}\t#{window_name}\t#{window_active}"
             "\t#{window_panes}\t#{pane_current_command}\t#{pane_current_path}\t#{window_activity}"
             "\t#{window_id}\t#{pane_id}"],
            capture_output=True, text=True, timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {}
    if result.returncode != 0:
        return {}
    windows: dict[str, list[dict]] = {}
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 8 or not parts[1].isdigit():
            continue
        windows.setdefault(parts[0], []).append({
            "index": int(parts[1]),
            "name": parts[2],
            "active": parts[3] == "1",
            "panes": int(parts[4]) if parts[4].isdigit() else 1,
            "command": parts[5],
            "cwd": parts[6],
            "activity": int(parts[7]) if parts[7].isdigit() else 0,
            "windowId": parts[8] if len(parts) > 8 else "",
            "paneId": parts[9] if len(parts) > 9 else "",
        })
    for items in windows.values():
        items.sort(key=lambda w: w["index"])
    return windows


def _pid_tty(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/fd/0")
    except OSError:
        return ""


def _pane_claude_sessions() -> dict[tuple[str, int], str]:
    """Map (tmux session, window index) -> Claude session id by process tree.

    Each pane's descendants are matched against Claude's own session registry
    (``<config>/sessions/<pid>.json``) in every known config dir, so the answer
    does not depend on cwd guessing. The process must be attached to the
    pane's own tty.
    """
    import json as _json
    from ...paths import get_session_dirs

    registry: dict[int, tuple[str, str]] = {}
    for sdir in get_session_dirs():
        try:
            names = os.listdir(sdir)
        except OSError:
            continue
        for fname in names:
            if not fname.endswith(".json") or not fname[:-5].isdigit():
                continue
            try:
                with open(os.path.join(sdir, fname)) as fh:
                    data = _json.load(fh)
            except (OSError, ValueError):
                continue
            pid, sid = data.get("pid"), data.get("sessionId")
            if isinstance(pid, int) and sid and os.path.isdir(f"/proc/{pid}"):
                registry[pid] = (str(sid), str(data.get("kind") or ""))
    if not registry:
        return {}

    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat") as fh:
                stat = fh.read()
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(ppid, []).append(int(entry))

    try:
        out = subprocess.run(
            ["tmux", "list-panes", "-a", "-F", "#{session_name}\t#{window_index}\t#{pane_pid}\t#{pane_tty}"],
            capture_output=True, text=True, timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {}
    mapping: dict[tuple[str, int], tuple[str, str]] = {}
    for line in out.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or not parts[1].isdigit() or not parts[2].isdigit():
            continue
        pane_tty = parts[3]
        key = (parts[0], int(parts[1]))
        stack, seen = [int(parts[2])], set()
        while stack:
            pid = stack.pop()
            if pid in seen:
                continue
            seen.add(pid)
            hit = registry.get(pid)
            # Background (``kind: bg``) sessions have no prompt in the pane
            # (e.g. under the ``claude agents`` dashboard), so typing into the
            # pane would not reach them: those windows stay terminals.
            if hit and (hit[1] == "bg" or _pid_tty(pid) != pane_tty):
                hit = None
            if hit and key not in mapping:
                mapping[key] = hit
            stack.extend(children.get(pid, []))
    return {k: v[0] for k, v in mapping.items()}


@router.get("/api/tmux/tree")
async def tmux_tree(
    request: Request,
    force_refresh: bool = Query(default=False),
    check_window: str | None = Query(default=None),
):
    """All tmux sessions on the host with their windows, for the sidebar's tmux view."""
    user = current_user(request)
    visible = await asyncio.to_thread(list_tmux_sessions, force_refresh)
    windows = await asyncio.to_thread(_tmux_windows_by_session)
    # Live agent sessions keyed by (tmux session, window index) so a window
    # that runs an agent can open as chat instead of a raw terminal.
    # The pane's own process tree is authoritative; the agent list's
    # tmuxSession (cwd/tty heuristics) only fills windows the scan missed.
    agents_by_window: dict[tuple[str, int], dict] = {}
    agents_by_window_list: dict[tuple[str, int], dict] = {}
    windows_by_id = {w["windowId"]: (name, w["index"])
                     for name, items in windows.items() for w in items if w.get("windowId")}
    try:
        agents = await asyncio.to_thread(list_tmux_agent_sessions, user)
    except Exception:
        logging.exception("tmux tree: agent session lookup failed")
        agents = []
    for a in agents:
        target = str(a.get("tmuxSession") or a.get("inTmux") or "")
        tname, _, rest = target.partition(":")
        widx = rest.split(".", 1)[0]
        harness_name = str(a.get("harness") or a.get("kind") or "")
        window_id = str(a.get("tmuxWindowId") or "")
        if window_id:
            # Discovery and list-windows are different snapshots. A renamed,
            # moved or reindexed window keeps its id; a deleted one does not.
            current = windows_by_id.get(window_id)
            if current is None:
                continue
            tname, index = current
            widx = str(index)
        elif tname and not rest and harness_name != "claude" and not a.get("tmuxExplicitTarget"):
            # A bare name is unambiguous only with one window. The active
            # window can be an unrelated shell, not this agent's window.
            wins = windows.get(tname) or []
            if len(wins) == 1:
                widx = str(wins[0]["index"])
        if tname and widx.isdigit():
            agents_by_window_list.setdefault((tname, int(widx)), {
                "sessionId": a.get("sessionId"),
                "harness": a.get("harness") or a.get("kind") or "claude",
                "title": a.get("title") or "",
                "paneId": a.get("tmuxPaneId") or "",
            })
    by_sid = {str(a.get("sessionId") or ""): a for a in agents}
    # A pane's process can still name the id Claude continued away from
    # ("continued-in"); the live transcript is the session that came from it.
    continued_to = {str(a["continuedFrom"]): str(a.get("sessionId") or "")
                    for a in agents if a.get("continuedFrom")}
    try:
        pane_sids = await asyncio.to_thread(_pane_claude_sessions)
    except Exception:
        logging.exception("tmux tree: pane process scan failed")
        pane_sids = {}
    for key, sid in pane_sids.items():
        if key in agents_by_window:
            continue
        sid = continued_to.get(sid) or sid
        a = by_sid.get(sid)
        if a is None:
            a = await asyncio.to_thread(get_agent_session, sid, "claude")
            if a and not await asyncio.to_thread(can_read_session, a, user):
                a = None
        if not a:
            continue
        sid = str(a.get("sessionId") or sid)  # the live successor when the pane names a continued-away id
        agents_by_window[key] = {
            "sessionId": sid,
            "harness": a.get("harness") or a.get("kind") or "claude",
            "title": a.get("title") or "",
        }
    for key, info in agents_by_window_list.items():
        agents_by_window.setdefault(key, info)
    from ...core.state import global_activity, global_activity_bg, global_activity_detail
    for info in agents_by_window.values():
        # One source for "is it running": the activity monitor (foreground turn
        # + live background tasks/subagents across all harnesses).
        act_key = f"{info.get('harness')}:{info.get('sessionId')}"
        state = global_activity.get(act_key)
        info["runtime"] = {"busy": "working", "waiting": "waiting", "background": "background"}.get(state or "", state or "")
        detail = global_activity_detail.get(act_key, "")
        if detail:
            info["runtimeDetail"] = detail
        bg_info = global_activity_bg.get(act_key)
        if bg_info:
            info["backgroundRunning"] = int(bg_info.get("background") or 0)
            info["subagentRunning"] = int(bg_info.get("subagents") or 0)
    if check_window:
        cw_sess, sep, cw_idx = str(check_window).rpartition(":")
        if sep and cw_sess and cw_idx.isdigit():
            target_info = agents_by_window.get((cw_sess, int(cw_idx)))
            if target_info:
                pane_target = str(target_info.get("paneId") or f"{cw_sess}:{cw_idx}")
                readiness = await asyncio.to_thread(
                    check_tmux_pane_auto_chat_ready,
                    pane_target,
                    str(target_info.get("harness") or ""),
                )
                if readiness.get("blocked"):
                    target_info["autoChatBlocked"] = True
                    if readiness.get("reason"):
                        target_info["autoChatBlockReason"] = readiness["reason"]
    out = []
    for s in visible:
        name = str(s.get("name") or "")
        if not name:
            continue
        out.append({
            "name": name,
            "attached": bool(s.get("attached")),
            "created": s.get("created"),
            "activity": s.get("activity"),
            "cwd": s.get("cwd") or "",
            "agentType": s.get("agentType") or "",
            "windows": [
                {**w, "agent": agents_by_window.get((name, w["index"]))}
                for w in windows.get(name, [])
            ],
        })
    out.sort(key=lambda s: str(s["name"]).lower())
    return JSONResponse(out)


_TMUX_TREE_NAME_RE = r"^[A-Za-z0-9_.-]{1,128}$"


def _tmux_run(argv: list[str]) -> dict:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=5)
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        return {"success": False, "error": f"tmux error: {e}"}
    if proc.returncode != 0:
        return {"success": False, "error": (proc.stderr or "tmux failed").strip()[:500]}
    return {"success": True}


@router.delete("/api/tmux/tree/{name}")
async def tmux_tree_kill_session(name: str, request: Request):
    """Kill a whole tmux session (single-user deployment: no ownership check)."""
    import re
    if not re.fullmatch(_TMUX_TREE_NAME_RE, name):
        return JSONResponse({"success": False, "error": "invalid tmux name"}, status_code=400)
    result = await asyncio.to_thread(_tmux_run, ["tmux", "kill-session", "-t", f"={name}"])
    audit_lifecycle("tree-kill-tmux", current_user(request), request, tmux=name,
                    success=bool(result.get("success")), error=result.get("error", ""))
    if result.get("success"):
        await asyncio.to_thread(list_tmux_sessions, True)
    return JSONResponse(result, status_code=200 if result["success"] else 400)


@router.delete("/api/tmux/tree/{name}/windows/{index}")
async def tmux_tree_kill_window(name: str, index: int, request: Request):
    """Kill one window; tmux drops the session itself if it was the last one."""
    import re
    if not re.fullmatch(_TMUX_TREE_NAME_RE, name) or index < 0:
        return JSONResponse({"success": False, "error": "invalid tmux target"}, status_code=400)
    result = await asyncio.to_thread(_tmux_run, ["tmux", "kill-window", "-t", f"={name}:{index}"])
    audit_lifecycle("tree-kill-tmux-window", current_user(request), request, tmux=f"{name}:{index}",
                    success=bool(result.get("success")), error=result.get("error", ""))
    if result.get("success"):
        await asyncio.to_thread(list_tmux_sessions, True)
    return JSONResponse(result, status_code=200 if result["success"] else 400)


async def _rename_body(request: Request) -> str:
    try:
        body = await request.json()
    except Exception:
        return ""
    return str((body or {}).get("newName") or "").strip() if isinstance(body, dict) else ""


@router.post("/api/tmux/tree/{name}/windows")
async def tmux_tree_new_window(name: str, request: Request):
    """Add a window to a tmux session; optional name, cwd and start command."""
    import re
    try:
        body = await request.json()
    except Exception:
        body = {}
    body = body if isinstance(body, dict) else {}
    if not re.fullmatch(_TMUX_TREE_NAME_RE, name):
        return JSONResponse({"success": False, "error": "invalid tmux name"}, status_code=400)
    win_name = str(body.get("windowName") or "").strip()
    cwd = os.path.expanduser(str(body.get("cwd") or "").strip())
    command = str(body.get("command") or "").strip()
    if len(win_name) > 64 or any(ord(c) < 32 for c in win_name):
        return JSONResponse({"success": False, "error": "窗口名不超过 64 个字符"}, status_code=400)
    if cwd and not os.path.isdir(cwd):
        return JSONResponse({"success": False, "error": f"目录不存在: {cwd}"}, status_code=400)
    start_command = command
    native_agy = command == "agy"
    native_hermes = command == "hermes"
    native_pane = native_agy or native_hermes
    agy_launcher = None
    if native_agy:
        from ...sessions.tooling import (
            _bashrc_source_cmd,
            _shell_quote,
            _which_tool,
            _write_tmux_launcher,
            agy_session_settings,
        )
        agy_bin = os.environ.get("MOSS_AGY_BIN") or _which_tool("agy")
        if not agy_bin or not os.path.isfile(agy_bin) or not os.access(agy_bin, os.X_OK):
            return JSONResponse({"success": False, "error": "Antigravity CLI (agy) not found; install agy or set MOSS_AGY_BIN"}, status_code=400)
        cwd = cwd or os.getcwd()
        user = current_user(request)
        owner_env = await asyncio.to_thread(launch_env, user.user_id, "agy", cwd)
        settings = agy_session_settings()
        settings["trustedWorkspaces"] = [cwd]
        if owner_env.get("GEMINI_API_KEY"):
            settings["modelProvider"] = "gemini"
        child_env = {**owner_env,
                     "MOSS_HOME": os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")),
                     "CC_AGENT_TYPE": "agy", "CC_OWNER_USER_ID": user.user_id,
                     "CC_OWNER_USERNAME": user.username}
        real_home = os.environ.get("HOME", os.path.expanduser("~"))
        is_system_mode = owner_env.get("MOSS_CONFIG_MODE") == "system"
        agy_home = owner_env.get("MOSS_AGY_HOME") or real_home
        setup = [
            f"export HOME='{_shell_quote(real_home)}'",
            _bashrc_source_cmd(real_home),
            f"export HOME='{_shell_quote(real_home)}'",
        ]
        if not is_system_mode and owner_env.get("MOSS_AGY_HOME"):
            setup.append("unset GEMINI_API_KEY GEMINI_BASE_URL AGY_LLM_GATEWAY_API_KEY")
        setup.extend("export " + key + "=" + shlex.quote(value) for key, value in child_env.items())
        args = ["env", "HOME=" + agy_home, agy_bin, "--settings", json.dumps(settings)]
        if owner_env.get("MOSS_AGY_MODEL"):
            args += ["--model", owner_env["MOSS_AGY_MODEL"]]
        # Secrets stay in the private launcher and the child environment.
        # Only the launcher path is typed into the pane or recorded in history.
        agy_launcher = await asyncio.to_thread(_write_tmux_launcher, name + "-agy-window", setup, shlex.join(args))
        if not agy_launcher:
            return JSONResponse({"success": False, "error": "Cannot create private AGY launcher"}, status_code=400)
        start_command = shlex.join(["bash", agy_launcher])
    elif native_hermes:
        from ...sessions.tooling import _bashrc_source_cmd, _shell_quote, _write_tmux_launcher, find_hermes_bin
        hermes_bin = find_hermes_bin()
        if not hermes_bin or not os.path.isfile(hermes_bin) or not os.access(hermes_bin, os.X_OK):
            return JSONResponse({"success": False, "error": "Hermes CLI (hermes) not found; install Hermes Agent or set MOSS_HERMES_BIN"}, status_code=400)
        cwd = cwd or os.getcwd()
        user = current_user(request)
        owner_env = await asyncio.to_thread(launch_env, user.user_id, "hermes", cwd)
        child_env = {**owner_env,
                     "MOSS_HOME": os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")),
                     "CC_AGENT_TYPE": "hermes", "CC_OWNER_USER_ID": user.user_id,
                     "CC_OWNER_USERNAME": user.username}
        real_home = os.environ.get("HOME", os.path.expanduser("~"))
        setup = [
            f"export HOME='{_shell_quote(real_home)}'",
            _bashrc_source_cmd(real_home),
            f"export HOME='{_shell_quote(real_home)}'",
        ]
        setup.extend("export " + key + "=" + shlex.quote(value) for key, value in child_env.items())
        args = [hermes_bin, "chat", "--accept-hooks", "--yolo"]
        if owner_env.get("MOSS_HERMES_MODEL"):
            args += ["--model", owner_env["MOSS_HERMES_MODEL"]]
        if owner_env.get("MOSS_HERMES_PROVIDER"):
            args += ["--provider", owner_env["MOSS_HERMES_PROVIDER"]]
        if owner_env.get("MOSS_HERMES_BASE_URL"):
            args += ["--base-url", owner_env["MOSS_HERMES_BASE_URL"]]
        if owner_env.get("MOSS_HERMES_API_KEY"):
            args += ["--api-key", owner_env["MOSS_HERMES_API_KEY"]]
        agy_launcher = await asyncio.to_thread(_write_tmux_launcher, name + "-hermes-window", setup, shlex.join(args))
        if not agy_launcher:
            return JSONResponse({"success": False, "error": "Cannot create private Hermes launcher"}, status_code=400)
        start_command = shlex.join(["bash", agy_launcher])
    fmt = "#{window_index}\t#{window_id}\t#{pane_id}" if native_pane else "#{window_index}"
    argv = ["tmux", "new-window", "-d", "-P", "-F", fmt, "-t", f"={name}:"]
    if win_name:
        argv += ["-n", win_name]
    if cwd:
        argv += ["-c", cwd]

    def _run():
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=5)
        except (subprocess.TimeoutExpired, FileNotFoundError) as e:
            return {"success": False, "error": f"tmux error: {e}"}
        if proc.returncode != 0:
            return {"success": False, "error": (proc.stderr or "tmux new-window failed").strip()[:500]}
        index = proc.stdout.strip()
        target = f"={name}:{index}"
        window_target = target
        pane_info = {}
        if native_pane:
            fields = index.split('\t')
            if len(fields) != 3 or not fields[0].isdigit() or not re.fullmatch(r'@\d+', fields[1]) or not re.fullmatch(r'%\d+', fields[2]):
                return {"success": False, "error": "Native window identity unavailable"}
            index, window_target, target = fields
            pane_info = {"tmuxWindowId": window_target, "tmuxPaneId": target}
        if win_name:
            subprocess.run(["tmux", "set-window-option", "-t", window_target, "automatic-rename", "off"],
                           capture_output=True, timeout=5)
        if start_command:
            # Typed into the new shell, like the user would.
            subprocess.run(["tmux", "send-keys", "-t", target, "-l", "--", start_command], capture_output=True, timeout=5)
            subprocess.run(["tmux", "send-keys", "-t", target, "Enter"], capture_output=True, timeout=5)
        return {"success": True, "index": int(index) if index.isdigit() else index, **pane_info}

    result = await asyncio.to_thread(_run)
    if agy_launcher and not result.get("success"):
        try:
            os.unlink(agy_launcher)
        except OSError:
            pass
    audit_lifecycle("tree-new-tmux-window", current_user(request), request, tmux=name,
                    window=result.get("index"), command=command,
                    success=bool(result.get("success")), error=result.get("error", ""))
    return JSONResponse(result, status_code=200 if result["success"] else 400)


@router.post("/api/tmux/tree/{name}/rename")
async def tmux_tree_rename_session(name: str, request: Request):
    import re
    new_name = await _rename_body(request)
    if not re.fullmatch(_TMUX_TREE_NAME_RE, name) or not re.fullmatch(_TMUX_TREE_NAME_RE, new_name):
        return JSONResponse({"success": False, "error": "名称只能包含字母、数字、_ . -"}, status_code=400)
    result = await asyncio.to_thread(_tmux_run, ["tmux", "rename-session", "-t", f"={name}", new_name])
    audit_lifecycle("tree-rename-tmux", current_user(request), request, tmux=name, newName=new_name,
                    success=bool(result.get("success")), error=result.get("error", ""))
    if result.get("success"):
        await asyncio.to_thread(list_tmux_sessions, True)
    return JSONResponse(result, status_code=200 if result["success"] else 400)


@router.post("/api/tmux/tree/{name}/windows/{index}/rename")
async def tmux_tree_rename_window(name: str, index: int, request: Request):
    import re
    new_name = await _rename_body(request)
    if not re.fullmatch(_TMUX_TREE_NAME_RE, name) or index < 0:
        return JSONResponse({"success": False, "error": "invalid tmux target"}, status_code=400)
    if not new_name or len(new_name) > 64 or any(ord(c) < 32 or ord(c) == 127 for c in new_name):
        return JSONResponse({"success": False, "error": "窗口名不能为空，且不超过 64 个字符"}, status_code=400)
    target = f"={name}:{index}"
    result = await asyncio.to_thread(_tmux_run, ["tmux", "rename-window", "-t", target, new_name])
    if result.get("success"):
        # Keep the name: otherwise tmux automatic-rename overwrites it.
        await asyncio.to_thread(_tmux_run, ["tmux", "set-window-option", "-t", target, "automatic-rename", "off"])
    audit_lifecycle("tree-rename-tmux-window", current_user(request), request, tmux=f"{name}:{index}",
                    newName=new_name, success=bool(result.get("success")), error=result.get("error", ""))
    return JSONResponse(result, status_code=200 if result["success"] else 400)


@router.post("/api/tmux/sessions/{name}/claim")
async def claim_tmux_session(name: str, request: Request):
    user = current_user(request)
    ok, error = await asyncio.to_thread(claim_tmux, name, user)
    if not ok:
        return JSONResponse({"ok": False, "error": error}, status_code=409)
    return JSONResponse({
        "ok": True,
        "name": name,
        "ownerUserId": user.user_id,
        "ownerUsername": user.username,
    })


@router.post("/api/tmux/sessions")
async def create_tmux(request: Request):
    body = await request.json()
    name = body.get("name", "").strip() or None
    work_dir = body.get("workDir", "").strip()
    resume_id = body.get("resumeSessionId")
    prompt = body.get("prompt") or body.get("initialPrompt")
    dangerous = body.get("dangerousMode", False)
    agent_type = body.get("agentType", "claude")
    if agent_type not in ("claude", "codex", "agy", "hermes"):
        return JSONResponse({"error": "agentType must be 'claude', 'codex', 'agy', or 'hermes'"}, status_code=400)
    if not work_dir:
        return JSONResponse({"error": "workDir is required"}, status_code=400)
    user = current_user(request)
    result = await asyncio.to_thread(
        create_tmux_session,
        name, work_dir, resume_id, dangerous, agent_type,
        user.user_id, user.username,
        prompt,
        manager_url=str(request.base_url).rstrip("/"),
    )
    if result.get("success"):
        await asyncio.to_thread(set_tmux_owner, result.get("name", ""), user)
        if resume_id and agent_type in ("claude", "codex", "agy", "hermes"):
            result["resumeSessionId"] = resume_id
            result["sessionId"] = resume_id
            result["agentType"] = agent_type
    return JSONResponse(result, status_code=200 if result["success"] else 400)


@router.delete("/api/tmux/sessions/{name}")
async def delete_tmux(name: str, request: Request):
    user = current_user(request)
    if not owns_tmux(name, user):
        audit_lifecycle("delete-tmux", user, request, tmux=name, success=False, error="Forbidden")
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(kill_tmux_session, name)
    audit_lifecycle("delete-tmux", user, request, tmux=name, success=bool(result.get("success")), error=result.get("error", ""))
    return JSONResponse(result, status_code=200 if result["success"] else 400)


@router.get("/api/tmux/sessions/{name}/capture")
async def capture_tmux(name: str, request: Request, lines: int = Query(default=80, ge=1, le=300)):
    if not owns_tmux(name, current_user(request)):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    result = await asyncio.to_thread(capture_tmux_session, name, lines)
    return JSONResponse(result, status_code=200 if result.get("success") else 400)


@router.post("/api/tmux/sessions/{name}/send")
async def send_to_tmux(name: str, request: Request):
    """Send text to a tmux session by name (works for Codex and unregistered Claude)."""
    import re
    import subprocess
    body = await request.json()
    if not owns_tmux(name, current_user(request)):
        return JSONResponse({"success": False, "error": "Forbidden"}, status_code=403)
    text = body.get("text", "").strip()
    if not text:
        return JSONResponse({"success": False, "error": "Empty text"}, status_code=400)
    if not re.match(r'^[a-zA-Z0-9_.-]+$', name):
        return JSONResponse({"success": False, "error": "Invalid session name"}, status_code=400)
    try:
        check = subprocess.run(["tmux", "has-session", "-t", name], capture_output=True, timeout=5)
        if check.returncode != 0:
            return JSONResponse({"success": False, "error": f"Session '{name}' not found"}, status_code=404)
        result = send_tmux_prompt(name, text)
        return JSONResponse(result, status_code=200 if result.get("success") else 500)
    except subprocess.CalledProcessError as e:
        return JSONResponse({"success": False, "error": str(e)}, status_code=500)
    except subprocess.TimeoutExpired:
        return JSONResponse({"success": False, "error": "Timeout"}, status_code=500)


@router.post("/api/sessions/migrate-to-tmux")
async def migrate_to_tmux(request: Request):
    user = current_user(request)
    sessions = await asyncio.to_thread(discover_sessions)
    sessions = filter_owned(sessions, user, "agent")
    non_tmux = [s for s in sessions if s["alive"] and not s["inTmux"] and s.get("hasHistory")]
    if not non_tmux:
        return JSONResponse({"migrated": 0, "message": "All sessions already in tmux"})
    results = []
    for s in non_tmux:
        sid, cwd, short = s["sessionId"], s["cwd"], s["cwdShort"]
        kill_result = await asyncio.to_thread(kill_session, sid)
        if not kill_result.get("success"):
            results.append({"sessionId": sid, "name": short, "status": "kill_failed"})
            continue
        await asyncio.sleep(1)
        tmux_result = await asyncio.to_thread(
            create_tmux_session, short, cwd, sid, False, "claude",
            user.user_id, user.username,
        )
        if tmux_result.get("success"):
            await asyncio.to_thread(set_tmux_owner, tmux_result.get("name", ""), user)
        status = "migrated" if tmux_result.get("success") else "resume_failed"
        results.append({"sessionId": sid, "name": short, "status": status})
    return JSONResponse({"migrated": len([r for r in results if r["status"] == "migrated"]), "details": results})
