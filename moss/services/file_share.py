"""Lifecycle management for the per-node MOSS file sharing sidecar."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
import uuid
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PORT_START = 8800
DEFAULT_PORT_END = 8999
DEFAULT_TTL_SECONDS = 24 * 60 * 60
MAX_TTL_SECONDS = 7 * 24 * 60 * 60
TOKEN_RE = re.compile(r"^[a-f0-9]{32}$")


def _state_dir() -> Path:
    return Path(os.path.expanduser(os.environ.get("MOSS_FILE_SHARE_STATE_DIR", "~/.moss/file_share")))


def _registry_path() -> Path:
    return _state_dir() / "registry.json"


def _lock_path() -> Path:
    return _state_dir() / "registry.lock"


@contextlib.contextmanager
def _registry_lock():
    directory = _state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with open(_lock_path(), "a+") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _load_registry() -> dict:
    try:
        with open(_registry_path()) as f:
            value = json.load(f)
        if isinstance(value, dict):
            value.setdefault("shares", {})
            return value
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": 1, "port": 0, "pid": 0, "shares": {}}


def _save_registry(registry: dict) -> None:
    path = _registry_path()
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(registry, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _app_python() -> str:
    """Use the interpreter selected by MOSS bootstrap, never the shell default."""
    persisted = Path(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))) / "app_python.sh"
    try:
        text = persisted.read_text()
        match = re.search(r'^APP_PYTHON=(.*)$', text, re.MULTILINE)
        if match:
            candidate = shlex.split(match.group(1))[0]
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    except (OSError, ValueError, IndexError):
        pass
    return sys.executable


def _hostname_ip() -> str:
    try:
        result = subprocess.run(["hostname", "-i"], capture_output=True, text=True, timeout=2, check=False)
        address = (result.stdout or "").split()
        if address:
            return address[0]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return os.environ.get("MOSS_FILE_SHARE_HOST", "127.0.0.1")


def _port_range() -> range:
    start = int(os.environ.get("MOSS_FILE_SHARE_PORT_START", DEFAULT_PORT_START))
    end = int(os.environ.get("MOSS_FILE_SHARE_PORT_END", DEFAULT_PORT_END))
    if start < 8000 or end > 8999 or start > end:
        raise ValueError("MOSS file share ports must be within 8000-8999")
    return range(start, end + 1)


def _port_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("0.0.0.0", port))
        except OSError:
            return False
    return True


def _choose_port() -> int:
    for port in _port_range():
        if _port_available(port):
            return port
    raise RuntimeError("No free 8xxx port is available for file sharing")


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError):
        return False


def _health(port: int) -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/__moss_health", timeout=1) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError):
        return False


def _ensure_server_locked(registry: dict) -> tuple[dict, bool]:
    port = int(registry.get("port") or 0)
    pid = int(registry.get("pid") or 0)
    if port and _pid_alive(pid):
        return registry, False

    port = _choose_port()
    registry = {"version": 1, "port": port, "pid": 0, "shares": registry.get("shares", {})}
    _save_registry(registry)
    log_path = _state_dir() / f"server-{port}.log"
    log_file = open(log_path, "ab")
    try:
        child = subprocess.Popen(
            [_app_python(), "-m", "moss.file_share_server", "--registry", str(_registry_path()), "--host", "0.0.0.0", "--port", str(port)],
            cwd=str(REPO_ROOT),
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        log_file.close()
    registry["pid"] = child.pid
    _save_registry(registry)
    return registry, True


def _wait_for_health(port: int, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _health(port):
            return
        time.sleep(0.05)
    raise RuntimeError(f"File share server failed to start on port {port}")


def _prune_expired(registry: dict, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    shares = registry.setdefault("shares", {})
    expired = [token for token, item in shares.items() if float(item.get("expiresAt", 0)) <= now]
    for token in expired:
        shares.pop(token, None)
    return bool(expired)


def create_file_share(path: str, ttl_seconds: int | float = DEFAULT_TTL_SECONDS) -> dict:
    resolved = Path(os.path.realpath(os.path.expanduser(path)))
    if not resolved.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    ttl = max(60, min(int(ttl_seconds or DEFAULT_TTL_SECONDS), MAX_TTL_SECONDS))
    with _registry_lock():
        registry = _load_registry()
        _prune_expired(registry)
        registry, _started = _ensure_server_locked(registry)
        token = uuid.uuid4().hex
        registry["shares"][token] = {
            "path": str(resolved),
            "name": resolved.name,
            "createdAt": time.time(),
            "expiresAt": time.time() + ttl,
        }
        _save_registry(registry)
        port = int(registry["port"])
    _wait_for_health(port)
    host = os.environ.get("MOSS_FILE_SHARE_HOST") or _hostname_ip()
    scheme = os.environ.get("MOSS_FILE_SHARE_SCHEME", "http")
    url_name = urllib.parse.quote(resolved.name)
    return {
        "success": True,
        "token": token,
        "name": resolved.name,
        "path": str(resolved),
        "port": port,
        "host": host,
        "url": f"{scheme}://{host}:{port}/f/{token}/{url_name}",
        "downloadUrl": f"{scheme}://{host}:{port}/f/{token}/{url_name}?download=1",
        "expiresAt": registry["shares"][token]["expiresAt"],
        "python": _app_python(),
    }


def list_file_shares() -> dict:
    with _registry_lock():
        registry = _load_registry()
        changed = _prune_expired(registry)
        if changed:
            _save_registry(registry)
        shares = [dict(item, token=token) for token, item in registry.get("shares", {}).items()]
        return {"running": bool(registry.get("port") and _pid_alive(int(registry.get("pid") or 0))), "port": int(registry.get("port") or 0), "shares": shares}


def revoke_file_share(token: str) -> dict:
    if not TOKEN_RE.match(token or ""):
        raise ValueError("Invalid share token")
    with _registry_lock():
        registry = _load_registry()
        removed = registry.get("shares", {}).pop(token, None)
        if removed is None:
            return {"success": False, "error": "Share not found"}
        if not registry["shares"]:
            pid = int(registry.get("pid") or 0)
            if _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            registry["pid"] = 0
        _save_registry(registry)
        return {"success": True, "token": token}


def stop_file_share_server() -> dict:
    with _registry_lock():
        registry = _load_registry()
        pid = int(registry.get("pid") or 0)
        if _pid_alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        registry["pid"] = 0
        registry["shares"] = {}
        _save_registry(registry)
        return {"success": True, "stopped": bool(pid)}
