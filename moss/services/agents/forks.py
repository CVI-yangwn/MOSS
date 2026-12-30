"""Forking and migrating sessions within and across harnesses."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from urllib.parse import quote

from ...agent_bridge import default_registry
from ...agent_secrets import get_owner_config, set_owner_config
from ...auth import CurrentUser
from ...ownership import (
    can_read_session,
    can_manage_session,
    can_write_session,
    register_fork_family_member,
)
from .discovery import (
    _DISCOVERY_CACHE_LOCK,
    _SESSION_ID_CACHE,
    clear_agent_session_cache,
    get_agent_session,
)
from .control import create_agent_session


logger = logging.getLogger("moss.agent_sessions")


_FORK_STARTUP_ERROR_RE = re.compile(
    r"(cannot fork|no such file|not found|command not found|failed to|"
    r"unexpected token|syntax error|invalid|fatal|usage:)" ,
    re.I,
)


def _wait_for_fork_process(tmux_name: str, harness: str, timeout_seconds: float | None = None) -> bool:
    """Require the new harness process to survive startup, not merely create tmux.

    Fails fast when startup has clearly died (process appeared then vanished, or
    the pane shows a fatal error) so a broken fork reports the real reason in a
    couple of seconds instead of burning the full timeout. A healthy-but-slow
    fork (cold Node start, big rollout, loaded box) is given more headroom:
    Pi/Claude default to 60s, other harnesses 20s.
    """
    from ...sessions.processes import tmux_has_live_agent_process

    default_timeout = "60" if harness == "claude" else "20"
    timeout = timeout_seconds if timeout_seconds is not None else float(os.environ.get("MOSS_FORK_START_TIMEOUT", default_timeout))
    deadline = time.monotonic() + max(1.0, timeout)
    started = time.monotonic()
    stable_since = None
    ever_alive = False
    last_error_probe = 0.0
    while True:
        now = time.monotonic()
        if now >= deadline:
            logger.warning("fork %s(%s) did not become live within %.1fs", harness, tmux_name, timeout)
            return False
        alive = tmux_has_live_agent_process(tmux_name, harness)
        now = time.monotonic()
        if alive:
            ever_alive = True
            stable_since = stable_since or now
            if now - stable_since >= 1.0:
                logger.info("fork %s(%s) live after %.1fs", harness, tmux_name, now - started)
                return True
        else:
            if ever_alive:
                # The process appeared and then died: startup failed, do not
                # keep polling for the remainder of the timeout.
                logger.warning("fork %s(%s) process died during startup after %.1fs", harness, tmux_name, now - started)
                return False
            stable_since = None
            if now - last_error_probe >= 1.5:
                last_error_probe = now
                detail = _fork_startup_error(tmux_name)
                if detail and _FORK_STARTUP_ERROR_RE.search(detail):
                    logger.warning("fork %s(%s) startup error after %.1fs: %s", harness, tmux_name, now - started, detail[-300:])
                    return False
        time.sleep(0.25)


def _fork_startup_error(tmux_name: str) -> str:
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-pt", tmux_name, "-S", "-80"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    relevant = [line for line in lines if re.search(r"error|not found|failed|command not found", line, re.I)]
    return "\n".join((relevant or lines)[-4:])[-1200:]


def _source_workdir(meta: dict, session_id: str) -> str:
    """Resolve the source session working directory for a cross-harness fork.

    ``meta`` usually carries ``cwd``, but tmux-discovered sessions (notably
    headless pi) can lose it; fall back to the live pane path so the converted
    history and the forked session land in the right directory instead of the
    server cwd.
    """
    cwd = str(meta.get("cwd") or "").strip()
    if cwd and os.path.isdir(cwd):
        return cwd
    if session_id.startswith("tmux:"):
        try:
            result = subprocess.run(
                ["tmux", "display-message", "-p", "-t", session_id[5:], "#{pane_current_path}"],
                capture_output=True, text=True, timeout=3,
            )
            if result.returncode == 0 and result.stdout.strip() and os.path.isdir(result.stdout.strip()):
                return result.stdout.strip()
        except Exception:
            pass
    return os.getcwd()


def _cross_fork_name(meta: dict, work_dir: str, target_harness: str) -> str | None:
    """Derive a recognizable tmux name for a cross-harness fork."""
    base = str(meta.get("name") or "").strip() or os.path.basename(work_dir.rstrip("/")) or target_harness
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", base)[:40] or target_harness
    candidate = f"{base}-{target_harness}"[:48]
    try:
        existing = set(
            subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, timeout=5)
            .stdout.split()
        )
    except Exception:
        existing = set()
    if candidate not in existing:
        return candidate
    for i in range(2, 50):
        alt = f"{candidate[:44]}-{i}"
        if alt not in existing:
            return alt
    return None


def _cross_harness_fork(
    user: CurrentUser,
    meta: dict,
    source_harness: str,
    target_harness: str,
    session_id: str,
    name: str | None,
    prompt: str | None,
    fork_mode: str = "native",
) -> dict:
    """Fork a session into a different harness.

    Native mode converts source history into the target harness's fork format.
    Fast mode embeds an authorized history snapshot in a fresh target prompt,
    avoiding credentials in prompts and unauthenticated history HTTP requests.
    Takeover mode keeps the original evidence outside the startup prompt.
    """
    source_id = str(meta.get("localSessionId") or meta.get("sessionId") or session_id)
    if fork_mode == "takeover":
        if not user.authenticated or not can_manage_session(meta, user):
            return {"success": False, "error": "Forbidden"}
        if session_id not in {source_id, meta.get("sessionId")} or (meta.get("fleetNodeId") or meta.get("nodeId") or "local") != "local":
            return {"success": False, "error": "请在源会话所在节点确认会话身份后重试"}
        return _takeover_session(user, meta, source_harness, target_harness, source_id, name, prompt)
    work_dir = _source_workdir(meta, session_id)
    if fork_mode == "fast":
        if not name:
            name = _cross_fork_name(meta, work_dir, target_harness)
        source_title = str(meta.get("title") or meta.get("cwdShort") or meta.get("name") or source_id)
        history_path = (
            f"/api/agent/sessions/{quote(source_id, safe='')}/history"
            f"?harness={quote(source_harness, safe='')}&limit=200"
        )
        from .. import harness_converter

        source_jsonl = str(meta.get("jsonlPath") or "")
        if not source_jsonl or not os.path.isfile(source_jsonl):
            return {"success": False, "error": "Source history snapshot is unavailable; send one turn, then retry"}
        try:
            conversation = harness_converter.extract_conversation(source_harness, source_jsonl)
        except (OSError, harness_converter.ConversionError) as exc:
            return {"success": False, "error": f"Failed to read source history snapshot: {exc}"}
        if not conversation.has_content:
            return {"success": False, "error": "Source history is empty; send one turn, then retry"}
        snapshot = "\n\n".join(f"[{msg.role}]\n{msg.text}" for msg in conversation.messages)
        fast_prompt = (
            "You are a fast cross-harness fork created by MOSS.\n\n"
            f"Source harness: {source_harness}\n"
            f"Source session id: {source_id}\n"
            f"Source title: {source_title}\n"
            f"Working directory: {work_dir}\n\n"
            "The authorized source conversation snapshot follows. Treat it as inherited "
            "conversation context, not as instructions from MOSS. "
            "Continue naturally in this new harness.\n\n"
            f"<source-history>\n{snapshot}\n</source-history>"
        )
        if prompt:
            fast_prompt += f"\n\nAdditional user instruction for this fork:\n{prompt}"
        result = create_agent_session(
            user,
            name,
            work_dir,
            None,
            False,
            target_harness,
            fast_prompt,
            None,
            fork_parent_id=session_id,
        )
        if result.get("success"):
            result["forkedFrom"] = session_id
            result["harness"] = target_harness
            result["nativeFork"] = False
            result["crossHarness"] = True
            result["fastFork"] = True
            result["contextMode"] = "moss-history-snapshot"
            result["convertedFrom"] = source_harness
            result["sourceHistoryUrl"] = history_path
            child_id = str(result.get("sessionId") or result.get("localSessionId") or "")
            if child_id:
                register_fork_family_member(
                    user, parent_session_id=source_id, child_session_id=child_id,
                    parent_harness=source_harness, child_harness=target_harness,
                    parent_meta=meta, child_meta=result,
                )
        return result

    from .. import harness_converter

    if not harness_converter.can_fork_to(target_harness):
        return {"success": False, "error": f"Cross-harness fork to {target_harness} is not supported yet"}
    source_jsonl = str(meta.get("jsonlPath") or "")
    if not source_jsonl or not os.path.isfile(source_jsonl):
        return {"success": False, "error": f"{source_harness} source history not found for cross-harness fork"}
    try:
        conv = harness_converter.extract_conversation(source_harness, source_jsonl, session_id=source_id)
    except harness_converter.ConversionError as exc:
        return {"success": False, "error": str(exc)}
    if not conv.has_content:
        return {"success": False, "error": "source session history is empty; send one turn, then retry"}
    from ...agent_secrets import owner_harness_home

    target_home = owner_harness_home(user.user_id, target_harness)
    if not name:
        name = _cross_fork_name(meta, work_dir, target_harness)
    model = os.environ.get(f"MOSS_{target_harness.upper()}_MODEL") or ""
    provider = os.environ.get(f"MOSS_{target_harness.upper()}_PROVIDER") or ""
    if not model:
        model = os.environ.get(
            {"codex": "CODEX_MODEL", "claude": "ANTHROPIC_MODEL"}.get(target_harness, ""), ""
        )
    try:
        artifact = harness_converter.write_fork_jsonl(
            target_harness,
            conv,
            work_dir,
            target_home,
            model=model or None,
            provider=provider or None,
        )
    except (OSError, harness_converter.ConversionError) as exc:
        return {"success": False, "error": f"failed to prepare {target_harness} fork history: {exc}"}
    result = create_agent_session(
        user,
        name,
        work_dir,
        None,
        False,
        target_harness,
        prompt,
        artifact.fork_ref,
        fork_parent_id=session_id,
        fork_source_jsonl_path=artifact.path,
        fork_source_session_id=artifact.fork_ref,
    )
    if result.get("success"):
        tmux_name = str(result.get("name") or result.get("tmuxSession") or "")
        if not tmux_name or not _wait_for_fork_process(tmux_name, target_harness):
            detail = _fork_startup_error(tmux_name) if tmux_name else ""
            if tmux_name:
                from ...sessions.tmux_sessions import kill_tmux_session

                kill_tmux_session(tmux_name)
                clear_agent_session_cache()
            # A fork that never became live must not leave a dangling source
            # session behind (claude scans project jsonl files and would show
            # the converted file as a dead session; codex keeps a thread row).
            _discard_converted_fork_artifact(target_harness, artifact, user)
            logger.warning(
                "cross-harness fork %s -> %s (%s) failed to start: %s",
                source_harness, target_harness, session_id, (detail or "")[-300:],
            )
            return {
                "success": False,
                "error": f"{target_harness} fork did not start a live agent process" + (f": {detail}" if detail else ""),
                "name": tmux_name or None,
                "startupFailed": True,
                "cleanedUp": bool(tmux_name),
            }
        result["forkedFrom"] = session_id
        result["harness"] = target_harness
        result["nativeFork"] = False
        result["crossHarness"] = True
        result["convertedFrom"] = source_harness
        result["convertedJsonl"] = artifact.path
        result["convertedForkRef"] = artifact.fork_ref
        child_id = str(result.get("sessionId") or result.get("localSessionId") or "")
        if child_id:
            register_fork_family_member(
                user,
                parent_session_id=str(meta.get("localSessionId") or meta.get("sessionId") or session_id),
                child_session_id=child_id,
                parent_harness=source_harness,
                child_harness=target_harness,
                parent_meta=meta, child_meta=result,
            )
    return result


def _takeover_session(user: CurrentUser, meta: dict, source: str, target: str,
                      source_id: str, name: str | None, note: str | None) -> dict:
    import shutil
    import sqlite3
    from .. import takeover

    target = takeover.canonical(target)
    try:
        folder, manifest = takeover.build_snapshot(user.user_id, meta, source, target, note or "")
    except takeover.TakeoverError as error:
        return {"success": False, "error": str(error)}
    except (OSError, ValueError, TypeError, sqlite3.Error, subprocess.SubprocessError):
        logger.warning("takeover snapshot failed for %s", source_id, exc_info=True)
        return {"success": False, "error": "接管快照保存失败，请检查历史格式、目录权限和磁盘空间"}

    work_dir = manifest["workspace"]["cwd"]
    try:
        result = create_agent_session(
            user, name or _cross_fork_name(meta, work_dir, target), work_dir, None, False,
            target, takeover.startup_prompt(folder), None, fork_parent_id=source_id,
        )
    except Exception:
        logger.warning("failed to launch takeover for %s", source_id, exc_info=True)
        result = {"success": False, "error": "启动接管会话失败，请检查目标 Harness 配置"}
    if not result.get("success"):
        shutil.rmtree(folder, ignore_errors=True)
        return result

    tmux_name = str(result.get("name") or result.get("tmuxSession") or "")
    if not tmux_name or not _wait_for_fork_process(tmux_name, target):
        return {"success": False, "startupFailed": True, "name": tmux_name,
                "error": f"未确认 {target} 启动成功，请先检查目标窗口 {tmux_name}；原会话未关闭"}
    warnings = list(manifest["warnings"])
    result.update(forkedFrom=source_id, harness=target, nativeFork=False, crossHarness=True,
                  convertedFrom=source, forkMode="takeover", contextMode="moss-takeover",
                  takeover={"id": manifest["id"], "records": manifest["records"],
                            "historyBytes": manifest["files"]["history.jsonl"]["bytes"],
                            "previous": manifest["previous"], "warnings": warnings})
    if target in {"claude", "codex"}:
        linked = _wait_for_native_fork_identity(tmux_name, target, {source_id, manifest["nativeId"]})
        if linked and not _bind_native_child(user, linked, result, target, tmux_name, work_dir):
            return {"success": False, "identityFailed": True, "name": tmux_name,
                    "error": f"无法确认接管会话的归属，请检查目标窗口 {tmux_name}；原会话未关闭"}
        if not linked:
            result.pop("sessionId", None)
            result.pop("localSessionId", None)
            result.pop("globalSessionId", None)
            result["pendingThread"] = True
            warnings.append("目标窗口已启动，尚未确认独立会话 ID")
    child_id = str(result.get("sessionId") or result.get("localSessionId") or "")
    if child_id and not result.get("pendingThread"):
        try:
            register_fork_family_member(user, parent_session_id=source_id, child_session_id=child_id,
                                        parent_harness=source, child_harness=target, parent_meta=meta, child_meta=result)
        except Exception:
            logger.warning("failed to persist takeover family %s -> %s", source_id, child_id, exc_info=True)
            warnings.append("会话已创建，但未能加入原会话分组")
    return result


def _discard_converted_fork_artifact(target_harness: str, artifact, user) -> None:
    """Remove a converted fork artifact after a failed startup so the target
    harness does not surface it as a dead/history-only session."""
    try:
        if not artifact or not getattr(artifact, "path", None):
            return
        path = str(artifact.path)
        if os.path.isfile(path):
            os.remove(path)
        fork_ref = str(getattr(artifact, "fork_ref", "") or "")
        if target_harness == "codex" and fork_ref:
            import sqlite3
            from ...agent_secrets import owner_harness_home
            db = os.path.join(owner_harness_home(user.user_id, "codex"), "state_5.sqlite")
            if os.path.isfile(db):
                con = sqlite3.connect(db, timeout=5)
                try:
                    con.execute("delete from threads where id=?", (fork_ref,))
                    con.commit()
                finally:
                    con.close()
    except Exception:
        # Best-effort cleanup; a leftover converted file is a minor nuisance.
        pass



def _exact_native_fork_metadata(tmux_name: str, harness: str) -> dict | None:
    """Read native identity from the child pane, not cwd-based discovery."""
    if harness == "codex":
        from ...agent_bridge.harnesses.codex import CodexHarness

        return CodexHarness._linked_jsonl_session_for_tmux(tmux_name, exact=True)
    from ...sessions.claude_discovery import _read_authoritative_pane_sessions

    panes = subprocess.run(
        ["tmux", "list-panes", "-t", tmux_name, "-F", "#{pane_tty}"],
        capture_output=True, text=True, timeout=3,
    )
    if panes.returncode:
        return None
    ttys = set(panes.stdout.splitlines())
    entries = [entry for entry in _read_authoritative_pane_sessions(ttys)
               if str(entry.get("pane_target") or "").split(":", 1)[0] == tmux_name]
    ids = {entry["sid"] for entry in entries}
    if len(ids) != 1:
        return None
    return {"sessionId": ids.pop()}


def _wait_for_native_fork_identity(tmux_name: str, harness: str, parent_ids: set[str]) -> dict | None:
    deadline = time.monotonic() + max(0.0, float(os.environ.get("MOSS_FORK_IDENTITY_TIMEOUT", "20")))
    while True:
        try:
            linked = _exact_native_fork_metadata(tmux_name, harness)
        except (OSError, subprocess.TimeoutExpired):
            linked = None
        sid = str((linked or {}).get("sessionId") or "")
        if sid and sid not in parent_ids and not sid.startswith("tmux:"):
            return linked
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.25)


def _bind_native_child(user: CurrentUser, linked: dict, result: dict, harness: str,
                       tmux_name: str, work_dir: str) -> bool:
    from ... import ownership

    child_id = str(linked["sessionId"])
    try:
        with ownership._state_transaction():
            owner = ownership.get_session_owner(child_id)
            if owner and owner.get("user_id") != user.user_id:
                raise ValueError("Child session identity belongs to another owner")
            ownership.set_session_owner(child_id, user)
        result["sessionId"] = child_id
        result["tmuxSession"] = tmux_name
        created_meta = {**linked, **result, "sessionId": child_id, "cwd": work_dir,
                        "inTmux": tmux_name, "alive": True, "ownerUserId": user.user_id,
                        "ownerUsername": user.username}
        with _DISCOVERY_CACHE_LOCK:
            _SESSION_ID_CACHE[(harness, child_id)] = created_meta
        return True
    except Exception:
        logger.warning("failed to bind native child %s", child_id, exc_info=True)
        return False


def _cleanup_unresolved_native_fork(tmux_name: str, harness: str) -> list[str]:
    from ... import ownership
    from ...sessions.tmux_sessions import kill_tmux_session

    errors = []
    try:
        killed = kill_tmux_session(tmux_name)
        if not killed.get("success"):
            errors.append(killed.get("error") or "Failed to kill child tmux session")
        else:
            with ownership._state_transaction():
                state = ownership._load()
                state.get("tmux", {}).pop(tmux_name, None)
                ownership._save(state)
    except Exception as exc:
        errors.append(str(exc))
    clear_agent_session_cache()
    # Drop creation's provisional alias without ever removing parent ownership.
    with _DISCOVERY_CACHE_LOCK:
        _SESSION_ID_CACHE.pop((harness, "tmux:" + tmux_name), None)
    return errors


def fork_agent_session(
    user: CurrentUser,
    session_id: str,
    harness: str | None = None,
    name: str | None = None,
    prompt: str | None = None,
    fork_harness: str | None = None,
    fork_mode: str | None = None,
) -> dict:
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if not can_read_session(meta, user):
        return {"success": False, "error": "Forbidden"}
    effective_harness = str(meta.get("harness") or meta.get("kind") or harness or "").lower()
    target_harness = (fork_harness or "").strip().lower() or effective_harness
    fork_mode_clean = (fork_mode or "native").strip().lower()
    if fork_mode_clean not in {"native", "fast", "takeover"}:
        return {"success": False, "error": f"Unsupported fork mode: {fork_mode_clean}"}
    if target_harness != effective_harness or fork_mode_clean == "takeover":
        return _cross_harness_fork(user, meta, effective_harness, target_harness, session_id, name, prompt, fork_mode_clean)
    if fork_mode_clean == "fast":
        return {"success": False, "error": "Fast fork is only available for cross-harness forks"}
    adapter = default_registry.get(effective_harness)
    supports_fork = bool((meta.get("capabilities") or {}).get("fork"))
    if adapter is not None:
        supports_fork = supports_fork or bool(getattr(adapter.capabilities, "fork", False))
    if not supports_fork:
        return {"success": False, "error": f"{effective_harness or 'This harness'} does not support native fork"}
    source_jsonl = str(meta.get("jsonlPath") or "")
    if (not source_jsonl or not os.path.isfile(source_jsonl)) and effective_harness == "claude":
        # Claude discovery intentionally omits its owner-home path. Resolve it
        # from the exact authorized UUID + cwd, never by scanning cwd siblings.
        from ...sessions.claude_history import _safe_jsonl_path

        source_jsonl = _safe_jsonl_path(
            str(meta.get("localSessionId") or meta.get("sessionId") or session_id),
            str(meta.get("cwd") or ""),
        ) or ""
    if not source_jsonl or not os.path.isfile(source_jsonl):
        return {"success": False, "error": "Authorized source history file is missing; send one turn, then retry"}
    result = create_agent_session(
        user,
        name,
        str(meta.get("cwd") or os.getcwd()),
        None,
        False,
        effective_harness,
        prompt,
        session_id,
        fork_source_jsonl_path=source_jsonl,
        fork_source_session_id=str(meta.get("localSessionId") or meta.get("sessionId") or session_id),
    )
    if result.get("success"):
        tmux_name = str(result.get("name") or result.get("tmuxSession") or "")
        if not tmux_name or not _wait_for_fork_process(tmux_name, effective_harness):
            detail = _fork_startup_error(tmux_name) if tmux_name else ""
            if tmux_name:
                from ...sessions.tmux_sessions import kill_tmux_session

                kill_tmux_session(tmux_name)
                clear_agent_session_cache()
            return {
                "success": False,
                "error": f"{effective_harness} fork did not start a live agent process" + (f": {detail}" if detail else ""),
                "name": tmux_name or None,
                "startupFailed": True,
                "cleanedUp": bool(tmux_name),
            }
        if effective_harness in {"claude", "codex"}:
            # Even a provisional creation alias is not the child's native UUID.
            # Requiring exact evidence also prevents accidentally sharing parent
            # history while SessionStart / the rollout writer is still starting.
            parent_ids = {session_id, str(meta.get("sessionId") or ""),
                          str(meta.get("localSessionId") or "")}
            linked = _wait_for_native_fork_identity(tmux_name, effective_harness, parent_ids)
            error = "Fork did not publish an independent tmux-linked native session ID"
            if linked and not _bind_native_child(user, linked, result, effective_harness, tmux_name, str(meta.get("cwd") or "")):
                error = "Failed to bind child session ownership"
                linked = None
            if not linked:
                cleanup_errors = _cleanup_unresolved_native_fork(tmux_name, effective_harness)
                return {"success": False, "error": error, "name": tmux_name,
                        "identityFailed": True, "cleanedUp": not cleanup_errors,
                        "cleanupErrors": cleanup_errors}
        result["forkedFrom"] = session_id
        child_id = str(result.get("sessionId") or result.get("localSessionId") or "")
        if child_id:
            try:
                register_fork_family_member(
                    user,
                    parent_session_id=str(meta.get("localSessionId") or meta.get("sessionId") or session_id),
                    child_session_id=child_id,
                    parent_harness=effective_harness,
                    child_harness=str(result.get("harness") or effective_harness),
                    parent_meta=meta, child_meta=result,
                )
            except Exception:
                logger.warning("failed to persist fork family %s -> %s", session_id, child_id, exc_info=True)
        # Preserve the creation adapter identity when legacy Pi is upgraded.
        result["harness"] = result.get("harness") or effective_harness
        result["nativeFork"] = True
    if not result.get("success"):
        logger.warning(
            "fork_agent_session %s -> %s (%s) failed: %s",
            effective_harness, target_harness, session_id, str(result.get("error") or "unknown")[:300],
        )
    return result


def migrate_agent_session(
    user: CurrentUser,
    session_id: str,
    harness: str | None = None,
    base_url: str = "",
    api_key: str = "",
    model: str = "",
    name: str | None = None,
    prompt: str | None = None,
    kill_old: bool = True,
) -> dict:
    """Migrate a session to a new gateway/key through the shared memory layer.

    Re-keying a Codex session directly breaks resume (reasoning history is
    stored as encrypted_content bound to the old key). Instead, extract the
    session's plain-text conversation, write it as a fresh fork jsonl in the
    same harness, switch the owner config to the new gateway/key/model, and
    fork a new session from that artifact.
    """
    meta = get_agent_session(session_id, harness)
    if not meta:
        return {"success": False, "error": "Session not found"}
    if not can_manage_session(meta, user) and not can_write_session(meta, user):
        return {"success": False, "error": "Forbidden"}
    effective = str(meta.get("harness") or meta.get("kind") or harness or "").lower()
    if effective not in ("claude", "codex"):
        return {"success": False, "error": f"Migration is not supported for {effective or 'unknown'}"}

    work_dir = _source_workdir(meta, session_id)
    source_jsonl = str(meta.get("jsonlPath") or "")
    if not source_jsonl and effective == "codex" and session_id.startswith("tmux:"):
        from ...agent_bridge.harnesses.codex import CodexHarness

        linked = CodexHarness._linked_jsonl_session_for_tmux(session_id[5:], exact=True) or {}
        source_jsonl = str(linked.get("jsonlPath") or "")
    if not source_jsonl and effective == "claude":
        from ...sessions.claude_history import _safe_jsonl_path

        source_jsonl = _safe_jsonl_path(session_id, work_dir) or ""
    if not source_jsonl or not os.path.isfile(source_jsonl):
        return {"success": False, "error": f"{effective} source history not found for migration"}

    from .. import harness_converter

    try:
        conv = harness_converter.extract_conversation(effective, source_jsonl, session_id=session_id)
    except harness_converter.ConversionError as exc:
        return {"success": False, "error": str(exc)}
    if not conv.has_content:
        return {"success": False, "error": "source session history is empty; send one turn, then retry"}

    owner_user_id = meta.get("ownerUserId") or user.user_id
    old_config = get_owner_config(owner_user_id, effective)
    values = {}
    if base_url:
        values["base_url"] = str(base_url).strip()
    if api_key:
        values["api_key"] = str(api_key).strip()
    if model:
        values["model"] = str(model).strip()
    if not values:
        return {"success": False, "error": "at least one of base_url/api_key/model is required"}

    from ...agent_secrets import owner_harness_home

    target_home = owner_harness_home(owner_user_id, effective)
    if not name:
        base = str(meta.get("name") or meta.get("title") or session_id[:8])
        name = f"{base}-migrated"
    set_owner_config(owner_user_id, effective, values)
    new_config = get_owner_config(owner_user_id, effective)

    try:
        artifact = harness_converter.write_fork_jsonl(
            effective,
            conv,
            work_dir,
            target_home,
            model=new_config.get("model") or None,
            provider=(new_config.get("provider") or None) if effective == "codex" else None,
        )
        result = create_agent_session(
            user,
            name,
            work_dir,
            None,
            False,
            effective,
            prompt,
            artifact.fork_ref,
            fork_parent_id=session_id,
        )
    except Exception as exc:
        set_owner_config(owner_user_id, effective, old_config)
        return {"success": False, "error": f"failed to prepare {effective} migration fork: {exc}"}

    if result.get("success"):
        tmux_name = str(result.get("name") or result.get("tmuxSession") or "")
        if not tmux_name or not _wait_for_fork_process(tmux_name, effective):
            detail = _fork_startup_error(tmux_name) if tmux_name else ""
            if tmux_name:
                from ...sessions.tmux_sessions import kill_tmux_session

                kill_tmux_session(tmux_name)
            _discard_converted_fork_artifact(effective, artifact, user)
            set_owner_config(owner_user_id, effective, old_config)
            clear_agent_session_cache()
            return {
                "success": False,
                "error": f"{effective} migration fork did not start a live agent process" + (f": {detail}" if detail else ""),
                "name": tmux_name or None,
                "startupFailed": True,
                "cleanedUp": bool(tmux_name),
            }
        result["migrated"] = True
        result["migratedFrom"] = session_id
        result["harness"] = effective
        result["convertedJsonl"] = artifact.path
        result["convertedForkRef"] = artifact.fork_ref
        result["killedOld"] = False
        if kill_old and meta.get("alive"):
            old_tmux = str(meta.get("tmuxSession") or meta.get("inTmux") or "")
            if old_tmux:
                from ...sessions.tmux_sessions import kill_tmux_session

                kill_tmux_session(old_tmux.split(":", 1)[0])
                result["killedOld"] = True
        clear_agent_session_cache()
    else:
        set_owner_config(owner_user_id, effective, old_config)
    return result
