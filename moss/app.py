"""FastAPI app for MOSS.

This is the slim entry point — all routes live in moss/api/.
"""

import os
import time
import contextlib

from .runtime_env import load_runtime_env

load_runtime_env()

import hashlib
import logging
from email.utils import formatdate

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from .api import all_routers

logging.basicConfig(level=logging.INFO)

_STARTED_MONOTONIC = time.monotonic()

app = FastAPI(title="MOSS")
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.get("/health")
async def health():
    """Liveness probe that actually exercises the event loop.

    The watchdog previously only checked that something was LISTENing on the
    port, which a wedged process still satisfies. Answering here proves the
    asyncio loop is scheduling work.
    """
    return JSONResponse({
        "ok": True,
        "service": "moss",
        "pid": os.getpid(),
        "uptimeSeconds": round(time.monotonic() - _STARTED_MONOTONIC, 1),
    })

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

for router in all_routers:
    app.include_router(router)


from . import lifecycle


@app.on_event("startup")
async def _start_memory_sync():
    await lifecycle.startup(_mcp_app, _mcp_exit_stack)


@app.on_event("shutdown")
async def _stop_fleet_runtime():
    await lifecycle.shutdown(_mcp_exit_stack)


def _validators(path: str) -> tuple[str, str]:
    """Return (etag, last_modified) for a static file, matching StaticFiles."""
    stat = os.stat(path)
    etag = '"%s"' % hashlib.md5(
        f"{stat.st_mtime}-{stat.st_size}".encode(), usedforsecurity=False
    ).hexdigest()
    return etag, formatdate(stat.st_mtime, usegmt=True)


def _conditional_file(request: Request, path: str) -> Response:
    """Serve an app shell with revalidation instead of unconditional re-download.

    Starlette's ``FileResponse`` never answers 304 (only ``StaticFiles`` does),
    and the old ``no-store`` header suppressed caching altogether, so every
    page load re-sent the whole ~600KB index.html. Now the browser revalidates
    and gets an empty 304 whenever the file has not changed.
    """
    try:
        etag, last_modified = _validators(path)
    except OSError:
        return FileResponse(path, headers={"Cache-Control": "no-cache, must-revalidate"})
    headers = {
        "Cache-Control": "no-cache, must-revalidate",
        "ETag": etag,
        "Last-Modified": last_modified,
    }
    if_none_match = request.headers.get("if-none-match", "")
    if if_none_match and etag in [tag.strip() for tag in if_none_match.split(",")]:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, headers=headers)


@app.get("/")
async def index(request: Request):
    return _conditional_file(request, os.path.join(STATIC_DIR, "index.html"))


@app.get("/api/app-version")
async def app_version():
    index_path = os.path.join(STATIC_DIR, "index.html")
    try:
        stat = os.stat(index_path)
        version = f"{int(stat.st_mtime)}-{stat.st_size}"
    except OSError:
        version = "unknown"
    return JSONResponse({"version": version})


@app.get("/multi")
async def multi_window(request: Request):
    return _conditional_file(request, os.path.join(STATIC_DIR, "multi.html"))


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request as StarletteRequest

class NoCacheStaticMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: StarletteRequest, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static/") and request.url.path.endswith((".html", ".js", ".css")):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

app.add_middleware(NoCacheStaticMiddleware)

# Remote MCP endpoint. The routes go on this app's own router rather than a
# Mount, so the public URL is exactly /mcp with no redirect. The bearer
# middleware is added last, i.e. outermost, so an unauthenticated request is
# rejected before gzip or any route work happens. The MCP SDK is an optional
# runtime dependency, so a missing one degrades to "no /mcp endpoint" instead of
# taking the whole session manager down with it.
_mcp_app = None
_mcp_exit_stack = contextlib.AsyncExitStack()
try:
    from .mcp_http import BearerAuthMiddleware, install_mcp

    _mcp_app = install_mcp(app)
    app.add_middleware(BearerAuthMiddleware)
except ImportError as exc:  # noqa: BLE001 - e.g. the `mcp` package is absent
    logging.warning("MCP transport disabled (%s); install the `mcp` package to enable /mcp", exc)

# Outermost of all: nothing below runs for a request that has no access token.
from .access_gate import AccessGate, enabled as _gate_enabled, load_token as _gate_token

app.add_middleware(AccessGate)
if _gate_enabled():
    _gate_token()  # create the token file before the first request
    logging.info("access gate on: non-local requests need the token in %s", os.environ.get("MOSS_HOME", "~/.moss") + "/access_token")
