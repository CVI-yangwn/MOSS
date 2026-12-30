"""File browser, upload, and share routes."""

import asyncio
import os
import re
import secrets
import subprocess
import tempfile
import time
from html import escape as html_escape

from fastapi import APIRouter, UploadFile, File, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from ..sessions.ids import _validate_session_id
from ..auth import current_user
from ..ownership import can_read_session
from ..services.agents.discovery import get_agent_cwd, get_agent_session
from ..services.file_share import create_file_share, list_file_shares, revoke_file_share

router = APIRouter()

_IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.svg', '.webp', '.bmp', '.ico'}
_HTML_EXTS = {'.html', '.htm'}
_TEXT_EXTS = {'.txt', '.md', '.csv', '.json', '.yaml', '.yml', '.xml', '.log',
              '.py', '.js', '.ts', '.css', '.sh', '.bash', '.toml', '.ini', '.cfg', '.conf'}
_MAX_FILE_SIZE = 50 * 1024 * 1024

_UPLOAD_DIR = os.environ.get(
    "MOSS_UPLOAD_DIR",
    os.path.join(tempfile.gettempdir(), "moss_uploads"),
)
_ALLOWED_UPLOAD_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
    ".mp4", ".mov", ".webm", ".avi", ".mkv", ".pdf",
}
_IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_VIDEO_EXT = {".mp4", ".mov", ".webm", ".avi", ".mkv"}
# Everything the chat file picker / paste / drop offers (index.html accept=).
# The agent reads these by path; the server only stores and serves them.
_SPREADSHEET_EXT = {".xls", ".xlsx", ".xlsm", ".csv", ".tsv"}
_DOCUMENT_EXT = {".doc", ".docx", ".ppt", ".pptx", ".txt", ".md", ".json", ".jsonl",
                 ".yaml", ".yml", ".xml", ".log"}
_ARCHIVE_EXT = {".zip", ".tar", ".gz", ".tgz"}
_ALLOWED_UPLOAD_EXT |= _SPREADSHEET_EXT | _DOCUMENT_EXT | _ARCHIVE_EXT
# Served inline as themselves; anything else is sent as a download so an
# uploaded .xml (or a file sniffed as HTML) can never run script on this origin.
_INLINE_UPLOAD_EXT = _IMAGE_EXT | _VIDEO_EXT | {".pdf"}
_MAX_UPLOAD_SIZE = 100 * 1024 * 1024

_SHARE_TEXT_EXT = {
    ".txt", ".csv", ".json", ".yaml", ".yml", ".xml", ".log",
    ".py", ".js", ".ts", ".css", ".sh", ".bash", ".toml", ".ini",
    ".cfg", ".conf", ".go", ".rs", ".java", ".c", ".cpp", ".h",
}

_FILE_LINE_SUFFIX_RE = re.compile(
    r"^(.*\.(?:py|js|ts|tsx|jsx|json|yaml|yml|toml|md|markdown|html?|css|sh|bash|go|rs|java|c|cpp|h|txt|csv|xml|log|ini|cfg|conf|pdf|png|jpe?g|gif|webp|bmp|svg))(?::\d+(?::\d+)?)$",
    re.IGNORECASE,
)


def _strip_file_line_suffix(path: str) -> str:
    raw = (path or "").strip()
    if raw.lower().startswith("file://"):
        raw = re.sub(r"^file://(?:localhost)?", "", raw, flags=re.IGNORECASE)
        if not raw.startswith("/"):
            raw = "/" + raw
    raw = raw.split("#", 1)[0].split("?", 1)[0]
    match = _FILE_LINE_SUFFIX_RE.match(raw)
    return match.group(1) if match else raw

_SHARE_MD_PAGE = """\
<!DOCTYPE html>
<html><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<script src="/static/vendor/marked.min.js"></script>
<script src="/static/vendor/highlight.min.js"></script>
<style>
body {{ max-width:860px; margin:40px auto; padding:0 20px; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif; line-height:1.6; color:#24292f; background:#fff; }}
pre {{ background:#f6f8fa; padding:16px; border-radius:6px; overflow-x:auto; }}
code {{ font-size:14px; }} pre code {{ background:none; }}
img {{ max-width:100%; }}
table {{ border-collapse:collapse; width:100%; }} th,td {{ border:1px solid #d0d7de; padding:8px 12px; }}
blockquote {{ border-left:4px solid #d0d7de; margin:0; padding:0 16px; color:#656d76; }}
h1,h2 {{ border-bottom:1px solid #d0d7de; padding-bottom:8px; }}
a {{ color:#0969da; }}
.hljs {{ background:#f6f8fa; }}
</style>
</head><body>
<div id="content"></div>
<script id="raw-md" type="text/plain">{content}</script>
<script>
const raw = document.getElementById('raw-md').textContent;
marked.setOptions({{ highlight: (code, lang) => {{ try {{ return lang && hljs.getLanguage(lang) ? hljs.highlight(code, {{language:lang}}).value : hljs.highlightAuto(code).value; }} catch(e) {{ return code; }} }} }});
document.getElementById('content').innerHTML = marked.parse(raw);
</script>
</body></html>"""

_SHARE_TEXT_PAGE = """\
<!DOCTYPE html>
<html><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<script src="/static/vendor/highlight.min.js"></script>
<style>
body {{ margin:0; padding:20px; background:#fff; }}
pre {{ background:#f6f8fa; padding:16px; border-radius:6px; overflow-x:auto; margin:0; }}
code {{ font-size:14px; }}
.hljs {{ background:#f6f8fa; }}
</style>
</head><body>
<pre><code class="{lang}">{content}</code></pre>
<script>hljs.highlightAll();</script>
</body></html>"""


def _classify_file(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext in _IMAGE_EXTS:
        return "image"
    if ext in _HTML_EXTS:
        return "html"
    if ext in _TEXT_EXTS:
        return "text"
    return "other"


_SNIFF_MAX_SIZE = 5 * 1024 * 1024


def _looks_like_text(path: str, size: int) -> bool:
    """Extension whitelist misses .go/.jsonl/.env/Makefile/...; sniff the head instead."""
    if size > _SNIFF_MAX_SIZE:
        return False
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    if not head:
        return True
    if b"\0" in head:
        return False
    try:
        head.decode("utf-8")
    except UnicodeDecodeError as exc:
        # A multi-byte char cut at the 4 KB boundary is still text.
        if exc.start < len(head) - 4:
            return False
    return True


def _safe_resolve(cwd: str, rel_path: str) -> str | None:
    resolved = os.path.realpath(os.path.join(cwd, rel_path))
    cwd_real = os.path.realpath(cwd)
    if not resolved.startswith(cwd_real + "/") and resolved != cwd_real:
        return None
    return resolved


def _extract_keyframes(video_path: str, max_frames: int = 8) -> list[str]:
    import subprocess, shutil
    if not shutil.which("ffprobe") or not shutil.which("ffmpeg"):
        return []
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", video_path],
            capture_output=True, text=True, timeout=10,
        )
        duration = float(probe.stdout.strip())
    except Exception:
        return []
    if duration <= 0:
        return []
    num_frames = min(max_frames, max(1, int(duration // 2)))
    interval = duration / (num_frames + 1)
    base = video_path.rsplit(".", 1)[0]
    frames = []
    for i in range(num_frames):
        ts = interval * (i + 1)
        out = f"{base}_frame{i}.jpg"
        try:
            subprocess.run(["ffmpeg", "-y", "-ss", str(ts), "-i", video_path, "-frames:v", "1", "-q:v", "2", out],
                           capture_output=True, timeout=15)
            if os.path.isfile(out) and os.path.getsize(out) > 0:
                frames.append(out)
        except Exception:
            continue
    return frames


def _transcode_to_h264(src: str) -> str | None:
    import subprocess, shutil
    if not shutil.which("ffprobe") or not shutil.which("ffmpeg"):
        return None
    try:
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", src],
            capture_output=True, text=True, timeout=10,
        )
        if probe.stdout.strip() in ("h264", "vp8", "vp9"):
            return None
    except Exception:
        return None
    dst = src.rsplit(".", 1)[0] + "_h264.mp4"
    try:
        subprocess.run(["ffmpeg", "-y", "-i", src, "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-c:a", "aac", "-movflags", "+faststart", dst],
                       capture_output=True, timeout=120)
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            os.remove(src)
            return dst
    except Exception:
        pass
    return None


@router.get("/api/files/{session_id}")
async def list_files(session_id: str, request: Request, path: str = ""):
    if not _validate_session_id(session_id) and not session_id.startswith("tmux:"):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)
    meta = await asyncio.to_thread(get_agent_session, session_id)
    if meta and not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    cwd, kind = await asyncio.to_thread(get_agent_cwd, session_id)
    if not cwd:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    def _list(rel: str) -> dict:
        target = _safe_resolve(cwd, rel) if rel else cwd
        if not target:
            return {"error": "Path not allowed"}
        if not os.path.isdir(target):
            return {"error": "Not a directory"}
        files = []
        try:
            for entry in os.scandir(target):
                if entry.name in ('__pycache__', 'node_modules'):
                    continue
                try:
                    stat = entry.stat()
                except OSError:
                    continue
                ftype = "dir" if entry.is_dir() else _classify_file(entry.name)
                if ftype == "other" and entry.is_file() and _looks_like_text(entry.path, stat.st_size):
                    ftype = "text"
                files.append({
                    "name": entry.name, "isDir": entry.is_dir(),
                    "size": stat.st_size if not entry.is_dir() else 0,
                    "mtime": stat.st_mtime,
                    "type": ftype,
                })
        except PermissionError:
            pass
        files.sort(key=lambda f: (0 if f["isDir"] else 1, -f["mtime"]))
        rel_current = os.path.relpath(target, cwd)
        if rel_current == ".":
            rel_current = ""
        return {"files": files, "path": rel_current, "cwd": cwd, "kind": kind, "parent": os.path.dirname(rel_current) if rel_current else None}

    return JSONResponse(await asyncio.to_thread(_list, path))


@router.get("/api/files/{session_id}/raw")
async def get_file_raw(session_id: str, request: Request, path: str = ""):
    if not _validate_session_id(session_id) and not session_id.startswith("tmux:"):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)
    if not path:
        return JSONResponse({"error": "path is required"}, status_code=400)
    meta = await asyncio.to_thread(get_agent_session, session_id)
    if meta and not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    cwd, _kind = await asyncio.to_thread(get_agent_cwd, session_id)
    if not cwd:
        return JSONResponse({"error": "Session not found"}, status_code=404)
    resolved = _safe_resolve(cwd, path)
    if not resolved:
        return JSONResponse({"error": "Path not allowed"}, status_code=403)
    if not os.path.isfile(resolved):
        return JSONResponse({"error": "File not found"}, status_code=404)
    if os.path.getsize(resolved) > _MAX_FILE_SIZE:
        return JSONResponse({"error": "File too large (>50MB)"}, status_code=413)
    return FileResponse(resolved)


@router.get("/api/files/{session_id}/diff")
async def get_file_diff(session_id: str, request: Request, path: str = ""):
    """Return unified git diff for a file in the session's cwd."""
    if not _validate_session_id(session_id) and not session_id.startswith("tmux:"):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)
    if not path:
        return JSONResponse({"error": "path is required"}, status_code=400)
    meta = await asyncio.to_thread(get_agent_session, session_id)
    if meta and not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    cwd, _kind = await asyncio.to_thread(get_agent_cwd, session_id)
    if not cwd:
        return JSONResponse({"error": "Session not found"}, status_code=404)

    def _get_diff():
        resolved = _safe_resolve(cwd, path)
        if not resolved:
            return {"error": "Path not allowed"}
        if not os.path.isfile(resolved):
            return {"error": "File not found"}
        git_dir = cwd
        while git_dir and git_dir != '/':
            if os.path.isdir(os.path.join(git_dir, '.git')):
                break
            git_dir = os.path.dirname(git_dir)
        else:
            return {"diff": None, "stat": None, "reason": "not a git repo"}
        rel_to_git = os.path.relpath(resolved, git_dir)
        try:
            diff_result = subprocess.run(
                ['git', 'diff', '--no-color', '--', rel_to_git],
                cwd=git_dir, capture_output=True, text=True, timeout=10
            )
            diff_text = diff_result.stdout.strip()
            if not diff_text:
                staged = subprocess.run(
                    ['git', 'diff', '--cached', '--no-color', '--', rel_to_git],
                    cwd=git_dir, capture_output=True, text=True, timeout=10
                )
                diff_text = staged.stdout.strip()
            if not diff_text:
                return {"diff": None, "stat": None, "reason": "no changes"}
            stat_result = subprocess.run(
                ['git', 'diff', '--stat', '--no-color', '--', rel_to_git],
                cwd=git_dir, capture_output=True, text=True, timeout=10
            )
            stat_line = stat_result.stdout.strip().split('\n')[-1] if stat_result.stdout.strip() else ""
            return {"diff": diff_text, "stat": stat_line}
        except (subprocess.TimeoutExpired, OSError):
            return {"diff": None, "stat": None, "reason": "git command failed"}

    result = await asyncio.to_thread(_get_diff)
    status = 403 if "error" in result else 200
    return JSONResponse(result, status_code=status)


def _git_root(cwd: str) -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=cwd,
                             capture_output=True, text=True, timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        return None
    root = out.stdout.strip()
    return root if out.returncode == 0 and root else None


def _git(root: str, *args: str, timeout: int = 10) -> str:
    out = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=root,
                         capture_output=True, text=True, timeout=timeout)
    return out.stdout


def _git_changes(cwd: str) -> dict:
    """Working-tree changes against HEAD, for the Git split panel."""
    root = _git_root(cwd)
    if not root:
        return {"repo": None, "files": [], "reason": "not a git repo"}
    branch = _git(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    counts: dict[str, tuple[str, str]] = {}
    for line in _git(root, "diff", "HEAD", "--numstat").splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            counts[parts[2]] = (parts[0], parts[1])
    files = []
    for line in _git(root, "status", "--porcelain=v1", "-uall").splitlines():
        if len(files) >= 2000:  # keep a huge untracked tree from stalling the panel
            break
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:]
        if " -> " in path:  # rename: show the new name
            path = path.split(" -> ", 1)[1]
        path = path.strip('"')
        add, dele = counts.get(path, ("", ""))
        if code == "??" and not add:
            full = _safe_resolve(root, path)
            try:
                with open(full, "rb") as fh:
                    data = fh.read(2_000_000)
                add = "-" if b"\0" in data[:8000] else str(data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1))
            except (OSError, TypeError):
                add = ""
        files.append({"path": path, "status": code.strip() or code, "add": add, "del": dele})
    files.sort(key=lambda f: f["path"])
    total = len(files)
    return {"repo": root, "repoName": os.path.basename(root), "branch": branch,
            "files": files[:500], "total": total}


def _git_file_diff(cwd: str, path: str) -> dict:
    root = _git_root(cwd)
    if not root:
        return {"diff": None, "reason": "not a git repo"}
    full = _safe_resolve(root, path)
    if not full:
        return {"error": "Path not allowed"}
    rel = os.path.relpath(full, os.path.realpath(root))
    tracked = subprocess.run(["git", "ls-files", "--error-unmatch", "--", rel], cwd=root,
                             capture_output=True, text=True, timeout=5).returncode == 0
    has_head = subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=root,
                              capture_output=True, text=True, timeout=5).returncode == 0
    if tracked or not os.path.exists(full):
        base = ["diff", "HEAD"] if has_head else ["diff", "--cached"]
        text = _git(root, *base, "--no-color", "--", rel)
    else:
        # Untracked: diff against /dev/null (exit code 1 is expected).
        text = _git(root, "diff", "--no-color", "--no-index", "--", "/dev/null", rel)
    if len(text) > 400_000:
        text = text[:400_000] + "\n… (diff truncated)"
    return {"diff": text or None, "path": rel}


@router.get("/api/files/{session_id}/git")
async def get_git_changes(session_id: str, request: Request, path: str = ""):
    """Changed files of the session's repo, or one file's diff when ``path`` is set."""
    if not _validate_session_id(session_id) and not session_id.startswith("tmux:"):
        return JSONResponse({"error": "Invalid session ID"}, status_code=400)
    meta = await asyncio.to_thread(get_agent_session, session_id)
    if meta and not can_read_session(meta, current_user(request)):
        return JSONResponse({"error": "Forbidden"}, status_code=403)
    cwd, _kind = await asyncio.to_thread(get_agent_cwd, session_id)
    if not cwd or not os.path.isdir(cwd):
        return JSONResponse({"error": "Session not found"}, status_code=404)
    try:
        if path:
            result = await asyncio.to_thread(_git_file_diff, cwd, path)
        else:
            result = await asyncio.to_thread(_git_changes, cwd)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return JSONResponse({"error": f"git failed: {exc}"}, status_code=500)
    return JSONResponse(result, status_code=403 if "error" in result else 200)


_SENSITIVE_SHARE_FILES = ("/etc/shadow", "/etc/gshadow", "/etc/sudoers")


def _is_blocked_share_path(path: str) -> bool:
    real = os.path.realpath(path)
    if real in _SENSITIVE_SHARE_FILES:
        return True
    moss_homes = {os.path.realpath(os.path.expanduser("~/.moss"))}
    env_moss_home = os.environ.get("MOSS_HOME", "").strip()
    if env_moss_home:
        moss_homes.add(os.path.realpath(os.path.expanduser(env_moss_home)))
    for mh in moss_homes:
        for sub in ("tmp", "uploads"):
            allowed = os.path.join(mh, sub)
            if real == allowed or real.startswith(allowed + os.sep):
                return False
    sensitive_dirs = set(moss_homes) | {
        os.path.realpath(os.path.expanduser("~/.ssh")),
        os.path.realpath(os.path.expanduser("~/.aws")),
        os.path.realpath(os.path.expanduser("~/.gnupg")),
    }
    for blocked in sensitive_dirs:
        if blocked and (real == blocked or real.startswith(blocked + os.sep)):
            return True
    return False


@router.get("/share")
async def share_file(path: str = "", raw: str = ""):
    path = _strip_file_line_suffix(path)
    if not path or not os.path.isabs(path):
        return JSONResponse({"error": "Absolute path required"}, status_code=400)
    if _is_blocked_share_path(path):
        return JSONResponse({"error": "Access to sensitive path is denied"}, status_code=403)
    if not os.path.isfile(path):
        return JSONResponse({"error": "File not found"}, status_code=404)
    if os.path.getsize(path) > _MAX_FILE_SIZE:
        return JSONResponse({"error": "File too large"}, status_code=413)
    name = os.path.basename(path)
    ext = os.path.splitext(name)[1].lower()
    sec_headers = {"X-Content-Type-Options": "nosniff"}
    if raw == "1":
        if ext in _IMAGE_EXTS or ext == ".pdf":
            return FileResponse(path, headers=sec_headers)
        return FileResponse(path, media_type="text/plain; charset=utf-8", headers=sec_headers)
    if ext == ".md":
        content = open(path, "r", errors="replace").read()
        return HTMLResponse(
            _SHARE_MD_PAGE.format(title=html_escape(name), content=content.replace("</script>", "<\\/script>")),
            headers=sec_headers,
        )
    if ext in (".html", ".htm"):
        return FileResponse(
            path,
            media_type="text/html",
            headers={**sec_headers, "Content-Security-Policy": "sandbox allow-downloads"},
        )
    if ext in _IMAGE_EXTS:
        return FileResponse(path, headers=sec_headers)
    if ext in _SHARE_TEXT_EXT:
        content = open(path, "r", errors="replace").read()
        return HTMLResponse(
            _SHARE_TEXT_PAGE.format(title=html_escape(name), content=html_escape(content), lang=html_escape(ext.lstrip("."))),
            headers=sec_headers,
        )
    return FileResponse(path, headers=sec_headers)


@router.post("/api/file-shares")
async def create_managed_file_share(request: Request):
    """Publish one local file through the managed per-node 8xxx sidecar."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    path = str(body.get("path") or "").strip()
    if not path:
        return JSONResponse({"success": False, "error": "path is required"}, status_code=400)
    if _is_blocked_share_path(path):
        return JSONResponse({"success": False, "error": "Access to sensitive path is denied"}, status_code=403)
    try:
        result = await asyncio.to_thread(
            create_file_share,
            path,
            body.get("ttlSeconds") or body.get("ttl_seconds") or 24 * 60 * 60,
        )
        return JSONResponse(result)
    except FileNotFoundError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=404)
    except (ValueError, RuntimeError, OSError) as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)


@router.get("/api/file-shares")
async def get_managed_file_shares():
    return JSONResponse(await asyncio.to_thread(list_file_shares))


@router.delete("/api/file-shares/{token}")
async def delete_managed_file_share(token: str):
    try:
        result = await asyncio.to_thread(revoke_file_share, token)
    except ValueError as exc:
        return JSONResponse({"success": False, "error": str(exc)}, status_code=400)
    return JSONResponse(result, status_code=200 if result.get("success") else 404)


@router.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    ext = os.path.splitext(file.filename or "file.png")[1].lower()
    if ext not in _ALLOWED_UPLOAD_EXT:
        return JSONResponse({"error": f"Unsupported file type: {ext}"}, status_code=400)
    data = await file.read()
    if len(data) > _MAX_UPLOAD_SIZE:
        return JSONResponse({"error": "File too large (max 100MB)"}, status_code=413)
    os.makedirs(_UPLOAD_DIR, exist_ok=True)
    name = f"{int(time.time())}_{secrets.token_hex(4)}{ext}"
    path = os.path.join(_UPLOAD_DIR, name)
    with open(path, "wb") as f:
        f.write(data)
    frames = []
    if ext in _VIDEO_EXT:
        transcoded = await asyncio.to_thread(_transcode_to_h264, path)
        if transcoded:
            path = transcoded
            name = os.path.basename(transcoded)
        frames = await asyncio.to_thread(_extract_keyframes, path)
    if ext in _IMAGE_EXT:
        media_type = "image"
    elif ext == ".pdf":
        media_type = "pdf"
    elif ext in _VIDEO_EXT:
        media_type = "video"
    elif ext in _SPREADSHEET_EXT:
        media_type = "spreadsheet"
    elif ext in _ARCHIVE_EXT:
        media_type = "archive"
    else:
        media_type = "document"
    result = {"path": path, "name": file.filename or name, "type": media_type, "serveName": name}
    if frames:
        result["frames"] = frames
    return JSONResponse(result)


@router.get("/api/uploads/{filename}")
async def serve_upload(filename: str):
    safe = os.path.basename(filename)
    path = os.path.join(_UPLOAD_DIR, safe)
    if not os.path.isfile(path):
        return JSONResponse({"error": "File not found"}, status_code=404)
    headers = {"X-Content-Type-Options": "nosniff"}
    if os.path.splitext(safe)[1].lower() not in _INLINE_UPLOAD_EXT:
        return FileResponse(path, filename=safe, media_type="application/octet-stream", headers=headers)
    return FileResponse(path, headers=headers)
