"""API route modules for MOSS."""

import os
from fastapi import APIRouter

from .queue import router as queue_router
from .activity import router as activity_router
from .files import router as files_router
from .sessions import router as sessions_router
from .voice import router as voice_router
from .ws import router as ws_router
from .experience import router as experience_router
from .settings import router as settings_router
from .rules import router as rules_router
from .hooks import router as hooks_router
from .tasks import router as tasks_router, workflow_router
from .terminal import router as terminal_router
from .verification import router as verification_router
from .auth import router as auth_router
from .agent import router as agent_router
from .collab import router as collab_router
from .worker import router as worker_router
from .fleet import router as fleet_router
from .sidecars import router as sidecar_router
from .attention import router as attention_router
from .system import router as system_router
from .canvas import router as canvas_router
from .mcp import router as mcp_router
from .host import router as host_router
from .alerts import router as alerts_router
from .git_ops import router as git_router
from .orchestrator import router as orchestrator_router
from .notes import router as notes_router


def _bool_env(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}

all_routers = [
    auth_router, agent_router, collab_router, queue_router, activity_router,
    files_router, sessions_router, voice_router, ws_router,
    experience_router, settings_router, rules_router,
    hooks_router, tasks_router, workflow_router,
    terminal_router, verification_router,
    worker_router, fleet_router,
    sidecar_router,
    attention_router,
    system_router,
    canvas_router,
    mcp_router,
    host_router,
    alerts_router,
    git_router,
    orchestrator_router,
    notes_router,
]

if _bool_env("MOSS_CLUSTER_ENABLED", False):
    from .cluster import router as cluster_router
    all_routers.append(cluster_router)
