"""Administrative MOSS service controls."""

from __future__ import annotations

import os
import shlex
import subprocess

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ..auth import current_user


router = APIRouter(tags=["system"])


@router.post("/api/system/restart")
async def restart_moss(request: Request):
    user = current_user(request)
    if not user.is_admin:
        return JSONResponse({"success": False, "error": "Admin privileges required"}, status_code=403)

    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    script = os.path.join(root, "scripts", "restart_moss.sh")
    if not os.path.isfile(script):
        return JSONResponse({"success": False, "error": "restart script not found"}, status_code=500)

    port = str(request.url.port or os.environ.get("MOSS_PORT") or "8602")
    env = os.environ.copy()
    env["MOSS_PORT"] = port
    cmd = f"sleep 0.4; exec bash {shlex.quote(script)}"
    try:
        subprocess.Popen(
            ["bash", "-lc", cmd],
            cwd=root,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        return JSONResponse({"success": False, "error": f"failed to start restart job: {exc}"}, status_code=500)

    return JSONResponse({"success": True, "restarting": True, "port": port}, status_code=202)
