"""Git source-control endpoints for the session Git panel.

Modeled on the VS Code SCM view / GitHub Desktop: changes are split into
staged, unstaged and untracked groups, files can be (un)staged or discarded,
staged work can be committed, and recent history is browsable. Pushing and
pulling are deliberately absent: they need credentials and are outward-facing.
"""

import asyncio
import hashlib
import os
import subprocess

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..auth import current_user
from ..ownership import can_manage_session, can_read_session, can_write_session
from ..services.agents.discovery import get_agent_session
from ..sessions.ids import _validate_session_id

router = APIRouter()

MAX_FILES = 500
MAX_DIFF = 400_000
CONFLICT_CODES = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}


class GitError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message, self.status = message, status


def _run(root: str, *args: str, timeout: int = 15, stdin: str | None = None,
         check: bool = False) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "--literal-pathspecs", "-c", "core.quotepath=off", "-c", "color.ui=never", *args],
        cwd=root, input=stdin, capture_output=True, text=True, timeout=timeout,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8"},
    )
    if check and proc.returncode != 0:
        raise GitError((proc.stderr or proc.stdout).strip() or f"git {args[0]} failed", 409)
    return proc


def _root(cwd: str) -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                             capture_output=True, text=True, timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        raise GitError("git unavailable", 500)
    root = out.stdout.removesuffix("\n")
    if out.returncode != 0 or not root:
        raise GitError("not a git repo", 404)
    return root


def _worktree_id(path: str) -> str:
    return hashlib.sha256(os.fsencode(path)).hexdigest()[:24]


def _worktrees(root: str) -> list[dict]:
    listing = _run(root, "worktree", "list", "--porcelain", "-z")
    if listing.returncode:
        return []
    trees = []
    for record in listing.stdout.split("\0\0"):
        fields = {}
        for line in record.split("\0"):
            key, _, value = line.partition(" ")
            fields[key] = value
        path = fields.get("worktree")
        if not path or "bare" in fields or "prunable" in fields or not os.path.isdir(path):
            continue
        trees.append({
            "id": _worktree_id(path), "path": path, "session": path == root,
            "branch": fields.get("branch", "").removeprefix("refs/heads/"),
            "head": fields.get("HEAD", "")[:8],
        })
    return trees


def _select_worktree(root: str, trees: list[dict], requested: str) -> str:
    if not requested or requested == _worktree_id(root):
        return root
    path = next((tree["path"] for tree in trees if tree["id"] == requested), None)
    if path and os.path.realpath(path) == path:
        common = _run(root, "rev-parse", "--path-format=absolute", "--git-common-dir", check=True).stdout
        target = _run(path, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
        if target.returncode == 0 and target.stdout == path + "\n" + common:
            return path
    raise GitError("所选工作树已移除或不属于当前仓库，请返回会话目录", 409)


def _rel(root: str, path: str) -> str:
    """Validate a repo-relative path and keep it inside the repository."""
    if not path or path.startswith("-") or "\0" in path:
        raise GitError("bad path")
    real_root = os.path.realpath(root)
    # Resolve the parent only: the file itself may be a symlink we must not follow.
    full = os.path.join(os.path.realpath(os.path.dirname(os.path.join(root, path))), os.path.basename(path))
    if full != real_root and not full.startswith(real_root + os.sep):
        raise GitError("path not allowed", 403)
    return os.path.relpath(full, real_root)


def _numstat(root: str, *args: str) -> dict[str, tuple[str, str]]:
    counts: dict[str, tuple[str, str]] = {}
    for line in _run(root, "diff", *args, "--numstat", "--no-renames").stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            counts[parts[2]] = (parts[0], parts[1])
    return counts


def _count_lines(root: str, path: str) -> str:
    try:
        with open(os.path.join(root, path), "rb") as fh:
            data = fh.read(2_000_000)
    except OSError:
        return ""
    if b"\0" in data[:8000]:
        return "-"
    return str(data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1))


def _status(root: str) -> dict:
    proc = _run(root, "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all", check=True)
    tokens = proc.stdout.split("\0")
    info = {"branch": "", "oid": "", "upstream": "", "ahead": 0, "behind": 0}
    entries: list[tuple[str, str, str]] = []  # (XY, path, origPath)
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if tok.startswith("# branch.head "):
            info["branch"] = tok[14:]
        elif tok.startswith("# branch.oid "):
            info["oid"] = tok[13:]
        elif tok.startswith("# branch.upstream "):
            info["upstream"] = tok[18:]
        elif tok.startswith("# branch.ab "):
            try:
                a, b = tok[12:].split()
                info["ahead"], info["behind"] = int(a[1:]), int(b[1:])
            except ValueError:
                pass
        elif tok[0] == "1":
            parts = tok.split(" ", 8)
            entries.append((parts[1], parts[8], ""))
        elif tok[0] == "2":
            parts = tok.split(" ", 9)
            entries.append((parts[1], parts[9], tokens[i] if i < len(tokens) else ""))
            i += 1
        elif tok[0] == "u":
            parts = tok.split(" ", 10)
            entries.append((parts[1], parts[10], ""))
        elif tok[0] == "?":
            entries.append(("??", tok[2:], ""))

    staged_counts = _numstat(root, "--cached")
    work_counts = _numstat(root)
    staged, changes, untracked, conflicts = [], [], [], []
    for xy, path, orig in entries:
        if xy in CONFLICT_CODES:
            conflicts.append({"path": path, "status": "!"})
            continue
        if xy == "??":
            if len(untracked) < MAX_FILES:
                untracked.append({"path": path, "status": "U", "add": _count_lines(root, path), "del": ""})
            continue
        x, y = xy[0], xy[1]
        if x != ".":
            a, d = staged_counts.get(path, ("", ""))
            staged.append({"path": path, "status": x, "add": a, "del": d, "oldPath": orig})
        if y != ".":
            a, d = work_counts.get(path, ("", ""))
            changes.append({"path": path, "status": y, "add": a, "del": d})
    for group in (staged, changes, untracked, conflicts):
        group.sort(key=lambda f: f["path"])
    total = len(staged) + len(changes) + len(untracked) + len(conflicts)
    return {
        "repo": root, "repoName": os.path.basename(root),
        "branch": info["branch"] if info["branch"] != "(detached)" else "",
        "detached": info["branch"] == "(detached)", "head": info["oid"][:8] if info["oid"] != "(initial)" else "",
        "upstream": info["upstream"], "ahead": info["ahead"], "behind": info["behind"],
        "staged": staged[:MAX_FILES], "changes": changes[:MAX_FILES],
        "untracked": untracked, "conflicts": conflicts, "total": total,
        "merging": _run(root, "rev-parse", "--verify", "-q", "MERGE_HEAD").returncode == 0,
    }


def _has_head(root: str) -> bool:
    return _run(root, "rev-parse", "--verify", "-q", "HEAD").returncode == 0


def _diff(root: str, path: str, staged: bool, untracked: bool, commit: str) -> dict:
    if commit:
        if not commit.isalnum():
            raise GitError("bad commit")
        args = ["show", "--format=", "--no-color", "--diff-merges=first-parent", "--patch", "-M", commit]
        if path:
            args += ["--", _rel(root, path)]
        text = _run(root, *args, timeout=20).stdout
    else:
        rel = _rel(root, path)
        if untracked:
            # Exit code 1 means "differences found" here.
            text = _run(root, "diff", "--no-color", "--no-index", "--", "/dev/null", rel).stdout
        elif staged:
            text = _run(root, "diff", "--cached", "--no-color", "-M", "--", rel).stdout
        else:
            text = _run(root, "diff", "--no-color", "--", rel).stdout
    if len(text) > MAX_DIFF:
        text = text[:MAX_DIFF] + "\n… (diff truncated)"
    return {"diff": text or None, "path": path}


def _log(root: str, limit: int, skip: int, scope: str = "", remotes: bool = True) -> dict:
    result = {"commits": [], "hasMore": False}
    revisions = []
    has_head = _has_head(root)
    if scope:
        revisions.append("--date-order")
        ref_groups = ["refs/heads"]
        if remotes:
            ref_groups.append("refs/remotes")
        else:
            revisions.append("--decorate-refs-exclude=refs/remotes/*")
        if not skip or scope not in {"all", "HEAD"}:
            branches = _run(root, "for-each-ref", "--format=%(refname)", *ref_groups, check=True).stdout.splitlines()
            if not skip:
                result["branches"] = branches
            if scope not in {"all", "HEAD"} and scope not in branches:
                raise GitError("分支不存在，请刷新提交图", 404)
        if scope == "all":
            revisions.extend(["--branches", "--tags"])
            if remotes:
                revisions.append("--remotes")
            if has_head:
                revisions.append("HEAD")
        elif scope != "HEAD":
            revisions.append(scope)
    if not has_head and scope in {"", "HEAD"}:
        return result
    fmt = "%H%x00%h%x00%s%x00%an%x00%at%x00%D%x00%P"
    out = _run(root, "log", "-z", "--decorate=short", f"-n{limit + 1}", f"--skip={skip}",
               f"--format={fmt}", *revisions, "--", check=True).stdout
    fields = out.split("\0")
    commits = []
    for offset in range(0, len(fields) - 6, 7):
        sha, short, subject, author, timestamp, refs, parents = fields[offset:offset + 7]
        commits.append({"sha": sha, "short": short, "subject": subject, "author": author,
                        "ts": int(timestamp or 0), "refs": refs.split(", ") if refs else [], "parents": parents.split()})
    result.update(commits=commits[:limit], hasMore=len(commits) > limit)
    return result


def _commit_files(root: str, sha: str) -> dict:
    if not sha.isalnum():
        raise GitError("bad commit")
    show = ["show", "--format=", "--diff-merges=first-parent"]
    status = _run(root, *show, "--name-status", "-M", sha).stdout
    counts = {}
    for line in _run(root, *show, "--numstat", "--no-renames", sha).stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            counts[parts[2]] = (parts[0], parts[1])
    files = []
    for line in status.splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        path = cols[-1]
        a, d = counts.get(path, ("", ""))
        files.append({"path": path, "status": cols[0][0], "add": a, "del": d})
    body = _run(root, "show", "--format=%B", "--no-patch", sha).stdout.strip()
    return {"files": files[:MAX_FILES], "message": body}


def _paths(root: str, body: dict) -> list[str]:
    paths = body.get("paths") or []
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise GitError("paths must be a list of strings")
    return [_rel(root, p) for p in paths]


def _act(root: str, action: str, body: dict) -> dict:
    if action == "stage":
        if body.get("all"):
            _run(root, "add", "-A", check=True)
        else:
            paths = _paths(root, body)
            if not paths:
                raise GitError("no paths")
            _run(root, "add", "-A", "--", *paths, check=True)
    elif action == "unstage":
        if body.get("all"):
            args = ["reset", "-q"] if _has_head(root) else ["rm", "-r", "-q", "--cached", "--", "."]
        else:
            paths = _paths(root, body)
            if not paths:
                raise GitError("no paths")
            args = ["reset", "-q", "--", *paths] if _has_head(root) else ["rm", "-r", "-q", "--cached", "--", *paths]
        _run(root, *args, check=True)
    elif action == "discard":
        # Tracked files go back to the index; untracked files are deleted.
        tracked = _paths(root, {"paths": body.get("tracked") or []})
        untracked = _paths(root, {"paths": body.get("untracked") or []})
        if not tracked and not untracked:
            raise GitError("no paths")
        if tracked:
            _run(root, "checkout", "--", *tracked, check=True)
        if untracked:
            _run(root, "clean", "-f", "-q", "--", *untracked, check=True)
    elif action == "commit":
        message = str(body.get("message") or "").strip()
        if not message:
            raise GitError("提交信息不能为空")
        args = ["commit", "-F", "-"]
        if body.get("stageAll"):
            args.insert(1, "-a")
        if body.get("amend"):
            args.append("--amend")
        proc = _run(root, *args, stdin=message, timeout=60)
        if proc.returncode != 0:
            raise GitError((proc.stderr or proc.stdout).strip() or "commit failed", 409)
        head = _run(root, "rev-parse", "--short", "HEAD").stdout.strip()
        return {"ok": True, "head": head}
    else:
        raise GitError("unknown action", 404)
    return {"ok": True}


def _run_in_worktree(root: str, allow_linked: bool, requested: str, fn, *args):
    trees = []
    if allow_linked and (fn is _status or (requested and requested != _worktree_id(root))):
        trees = _worktrees(root)
    target = _select_worktree(root, trees, requested)
    result = fn(target, *args)
    if fn is _status:
        result.update(worktrees=trees, worktree=_worktree_id(target))
    return result


async def _context(session_id: str, request: Request, write: bool):
    if not _validate_session_id(session_id) and not session_id.startswith("tmux:"):
        raise GitError("Invalid session ID")
    meta = await asyncio.to_thread(get_agent_session, session_id)
    user = current_user(request)
    if not meta:
        raise GitError("Session not found", 404)
    if not (can_write_session(meta, user) if write else can_read_session(meta, user)):
        raise GitError("Forbidden", 403)
    cwd = meta.get("cwd")
    if not cwd or not os.path.isdir(cwd):
        raise GitError("Session not found", 404)
    return await asyncio.to_thread(_root, cwd), can_manage_session(meta, user)


async def _respond(fn, *args):
    try:
        return JSONResponse(await asyncio.to_thread(fn, *args))
    except GitError as exc:
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return JSONResponse({"error": f"git failed: {exc}"}, status_code=500)


async def _guarded(session_id: str, request: Request, write: bool, fn, *args):
    try:
        root, allow_linked = await _context(session_id, request, write)
    except GitError as exc:
        if exc.message == "not a git repo":
            return JSONResponse({"repo": None, "reason": "not a git repo"})
        return JSONResponse({"error": exc.message}, status_code=exc.status)
    requested = request.query_params.get("worktree", "")
    return await _respond(_run_in_worktree, root, allow_linked, requested, fn, *args)


@router.get("/api/git/{session_id}/status")
async def git_status(session_id: str, request: Request):
    return await _guarded(session_id, request, False, _status)


@router.get("/api/git/{session_id}/diff")
async def git_diff(session_id: str, request: Request, path: str = "", staged: bool = False,
                   untracked: bool = False, commit: str = ""):
    if not path and not commit:
        return JSONResponse({"error": "path required"}, status_code=400)
    return await _guarded(session_id, request, False, _diff, path, staged, untracked, commit)


@router.get("/api/git/{session_id}/log")
async def git_log(session_id: str, request: Request, limit: int = 30, skip: int = 0, scope: str = "", remotes: bool = True):
    return await _guarded(session_id, request, False, _log, max(1, min(limit, 100)), max(0, skip), scope, remotes)


@router.get("/api/git/{session_id}/commit/{sha}")
async def git_commit(session_id: str, sha: str, request: Request):
    return await _guarded(session_id, request, False, _commit_files, sha)


@router.post("/api/git/{session_id}/{action}")
async def git_action(session_id: str, action: str, request: Request):
    if action not in {"stage", "unstage", "discard", "commit"}:
        return JSONResponse({"error": "unknown action"}, status_code=404)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad body"}, status_code=400)
    return await _guarded(session_id, request, True, _act, action, body)
