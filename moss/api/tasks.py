"""Task Board API — cross-session task delegation and workflow orchestration."""

from typing import Optional
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from ..services.task_board import (
    create_task, get_task, list_tasks, delete_task,
    claim_task, start_task, complete_task, fail_task, release_task,
    create_workflow, get_workflow, list_workflows, get_workflow_progress,
    get_metrics, get_stats, codex_adapter,
    VALID_STATUSES, VALID_ASSIGNEE_TYPES, WORKFLOW_TEMPLATES,
)

router = APIRouter(prefix="/api/tasks", tags=["tasks"])
workflow_router = APIRouter(prefix="/api/workflows", tags=["workflows"])


# ─── Request Models ──────────────────────────────────────────────────────────

class CreateTaskRequest(BaseModel):
    title: str
    spec: str
    creator: str
    assignee_type: str = "any"
    depends_on: list[str] = Field(default_factory=list)
    ttl: int = 3600
    metadata: dict = Field(default_factory=dict)
    auto_route: bool = False
    race_count: int = 0


class ClaimRequest(BaseModel):
    session_id: str


class CompleteRequest(BaseModel):
    result: str
    artifacts: list[str] = Field(default_factory=list)


class FailRequest(BaseModel):
    error: str


class CreateWorkflowRequest(BaseModel):
    template: str
    inputs: list[dict] = Field(default_factory=list)
    steps: Optional[list[dict]] = None
    creator: str


# ─── Task CRUD ───────────────────────────────────────────────────────────────

@router.post("")
async def api_create_task(req: CreateTaskRequest):
    if req.assignee_type not in VALID_ASSIGNEE_TYPES:
        raise HTTPException(400, f"assignee_type must be one of {VALID_ASSIGNEE_TYPES}")
    task = create_task(
        title=req.title,
        spec=req.spec,
        creator=req.creator,
        assignee_type=req.assignee_type,
        depends_on=req.depends_on,
        ttl=req.ttl,
        metadata=req.metadata,
        auto_route=req.auto_route,
        race_count=req.race_count,
    )
    return task


@router.get("")
async def api_list_tasks(
    status: Optional[str] = None,
    assignee_type: Optional[str] = None,
    creator: Optional[str] = None,
    workflow_id: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
):
    return list_tasks(
        status=status,
        assignee_type=assignee_type,
        creator=creator,
        workflow_id=workflow_id,
        limit=limit,
    )


@router.get("/stats")
async def api_task_stats():
    return get_stats()


@router.get("/metrics")
async def api_task_metrics(
    workflow_id: Optional[str] = None,
    limit: int = Query(100, ge=1, le=500),
):
    return get_metrics(workflow_id=workflow_id, limit=limit)


@router.get("/poll")
async def api_poll_tasks(
    assignee_type: Optional[str] = None,
    session_id: Optional[str] = None,
):
    """Get available tasks for claiming."""
    tasks = list_tasks(status="pending", assignee_type=assignee_type)
    # Filter out tasks with unresolved dependencies
    all_tasks = {t["id"]: t for t in list_tasks(limit=500)}
    available = []
    for t in tasks:
        deps_resolved = all(
            all_tasks.get(dep_id, {}).get("status") == "done"
            for dep_id in t.get("depends_on", [])
        )
        if deps_resolved:
            available.append(t)
    return available


@router.get("/templates")
async def api_list_templates():
    return WORKFLOW_TEMPLATES


@router.get("/{task_id}")
async def api_get_task(task_id: str):
    task = get_task(task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    return task


@router.delete("/{task_id}")
async def api_delete_task(task_id: str):
    if delete_task(task_id):
        return {"status": "deleted"}
    raise HTTPException(404, "Task not found")


# ─── Lifecycle ───────────────────────────────────────────────────────────────

@router.post("/{task_id}/claim")
async def api_claim_task(task_id: str, req: ClaimRequest):
    task = claim_task(task_id, req.session_id)
    if not task:
        raise HTTPException(409, "Cannot claim: task not pending or dependencies unresolved")
    return task


@router.post("/{task_id}/start")
async def api_start_task(task_id: str):
    task = start_task(task_id)
    if not task:
        raise HTTPException(409, "Cannot start: task not claimed")
    return task


@router.post("/{task_id}/complete")
async def api_complete_task(task_id: str, req: CompleteRequest):
    task = complete_task(task_id, req.result, req.artifacts)
    if not task:
        raise HTTPException(409, "Cannot complete: task not claimed/running")
    return task


@router.post("/{task_id}/fail")
async def api_fail_task(task_id: str, req: FailRequest):
    task = fail_task(task_id, req.error)
    if not task:
        raise HTTPException(409, "Cannot fail: task not claimed/running")
    return task


@router.post("/{task_id}/release")
async def api_release_task(task_id: str):
    task = release_task(task_id)
    if not task:
        raise HTTPException(409, "Cannot release: task not claimed/running")
    return task


@router.post("/{task_id}/submit-codex")
async def api_submit_to_codex(task_id: str):
    """Submit a pending/claimed task to Codex for execution."""
    task = get_task(task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    if task["status"] not in ("pending", "claimed"):
        raise HTTPException(409, "Task must be pending or claimed to submit to codex")
    if not codex_adapter.can_submit():
        raise HTTPException(503, "Codex CLI not available on this host")
    # Claim it for codex
    if task["status"] == "pending":
        task = claim_task(task_id, "codex")
        if not task:
            raise HTTPException(409, "Cannot claim task")
    pid = codex_adapter.submit(task)
    if pid:
        return {"status": "submitted", "pid": pid}
    raise HTTPException(500, "Failed to submit to codex")


# ─── Workflow ────────────────────────────────────────────────────────────────

@workflow_router.post("")
async def api_create_workflow(req: CreateWorkflowRequest):
    if req.template not in WORKFLOW_TEMPLATES:
        raise HTTPException(400, f"template must be one of {list(WORKFLOW_TEMPLATES.keys())}")
    workflow = create_workflow(
        template=req.template,
        inputs=req.inputs,
        creator=req.creator,
        steps=req.steps,
    )
    return workflow


@workflow_router.get("")
async def api_list_workflows(limit: int = Query(20, ge=1, le=100)):
    return list_workflows(limit=limit)


@workflow_router.get("/{workflow_id}")
async def api_get_workflow(workflow_id: str):
    workflow = get_workflow(workflow_id)
    if not workflow:
        raise HTTPException(404, "Workflow not found")
    return workflow


@workflow_router.get("/{workflow_id}/progress")
async def api_workflow_progress(workflow_id: str):
    progress = get_workflow_progress(workflow_id)
    if "error" in progress:
        raise HTTPException(404, progress["error"])
    return progress


@workflow_router.get("/{workflow_id}/tasks")
async def api_workflow_tasks(workflow_id: str):
    return list_tasks(workflow_id=workflow_id, limit=200)


@workflow_router.get("/{workflow_id}/result")
async def api_workflow_result(workflow_id: str):
    workflow = get_workflow(workflow_id)
    if not workflow:
        raise HTTPException(404, "Workflow not found")
    if workflow["status"] != "done":
        raise HTTPException(409, f"Workflow not done yet (status: {workflow['status']})")
    return {
        "workflow_id": workflow_id,
        "template": workflow["template"],
        "result": workflow.get("step_results", {}).get("aggregated", ""),
    }
