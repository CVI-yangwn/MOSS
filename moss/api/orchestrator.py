"""REST API routes for cross-harness delegation and supervision loops."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..auth import current_user
from ..services.merge_council import (
    add_council_member,
    council_action,
    create_merge_council,
    delete_merge_council,
    get_merge_council,
    list_merge_councils,
    remove_council_member,
    resolve_council_deadlock,
    set_council_mediator,
    start_merge_council,
    update_council_mediator_cwd,
    update_council_member,
    update_merge_council,
)
from ..services.orchestrator import (
    cancel_delegation,
    create_delegation,
    create_supervision_loop,
    get_supervision_loop,
    list_delegations,
    list_supervision_loops,
    loop_action,
    trigger_loop_review,
)

router = APIRouter()


class DelegateBody(BaseModel):
    parentSessionId: str
    parentHarness: str = ""
    targetHarness: str
    taskPrompt: str
    targetSessionId: str = ""
    contextMode: str = "git_diff"
    autoReportBack: bool = True
    cwd: str = ""


class LoopCreateBody(BaseModel):
    builderSessionId: str
    builderHarness: str = ""
    reviewerHarness: str = "codex"
    reviewerSessionId: str = ""
    edgeType: str = "review"
    mode: str = "confirm"
    maxRounds: int = 3
    requireDiff: bool = True
    instructions: str = ""
    name: str = ""
    cwd: str = ""


class LoopActionBody(BaseModel):
    action: str
    mode: str = ""
    feedback: str = ""
    instructions: str = ""
    cwd: str = ""


class TriggerReviewBody(BaseModel):
    instructions: str = ""


@router.post("/api/orchestrator/delegate")
async def api_create_delegation(body: DelegateBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(
        create_delegation,
        user=user,
        parent_session_id=body.parentSessionId,
        parent_harness=body.parentHarness,
        target_harness=body.targetHarness,
        task_prompt=body.taskPrompt,
        target_session_id=body.targetSessionId,
        context_mode=body.contextMode,
        auto_report_back=body.autoReportBack,
        cwd=body.cwd,
    )
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.get("/api/orchestrator/delegations")
async def api_list_delegations(
    request: Request,
    parentSessionId: str = Query(default=""),
    limit: int = Query(default=30, ge=1, le=200),
):
    user = current_user(request)
    items = await asyncio.to_thread(list_delegations, user, parentSessionId, limit)
    return JSONResponse({"success": True, "delegations": items})


@router.post("/api/orchestrator/delegations/{delegation_id}/cancel")
async def api_cancel_delegation(delegation_id: str, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(cancel_delegation, user, delegation_id)
    code = 200 if res.get("success") else (404 if res.get("error") == "Delegation not found" else 403)
    return JSONResponse(res, status_code=code)


@router.post("/api/orchestrator/loops")
async def api_create_loop(body: LoopCreateBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(
        create_supervision_loop,
        user=user,
        builder_session_id=body.builderSessionId,
        builder_harness=body.builderHarness,
        reviewer_harness=body.reviewerHarness,
        reviewer_session_id=body.reviewerSessionId,
        edge_type=body.edgeType,
        mode=body.mode,
        max_rounds=body.maxRounds,
        require_diff=body.requireDiff,
        instructions=body.instructions,
        name=body.name,
        cwd=body.cwd,
    )
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.get("/api/orchestrator/loops")
async def api_list_loops(request: Request, builderSessionId: str = Query(default="")):
    user = current_user(request)
    items = await asyncio.to_thread(list_supervision_loops, user, builderSessionId)
    return JSONResponse({"success": True, "loops": items})


@router.get("/api/orchestrator/loops/{loop_id}")
async def api_get_loop(loop_id: str, request: Request):
    user = current_user(request)
    item = await asyncio.to_thread(get_supervision_loop, user, loop_id)
    if not item:
        return JSONResponse({"success": False, "error": "Loop not found"}, status_code=404)
    return JSONResponse({"success": True, "loop": item})


@router.delete("/api/orchestrator/loops/{loop_id}")
async def api_delete_loop(loop_id: str, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(loop_action, user, loop_id, "delete")
    return JSONResponse(res, status_code=200 if res.get("success") else 404)


@router.post("/api/orchestrator/loops/{loop_id}/trigger-review")
async def api_trigger_review(loop_id: str, request: Request, body: TriggerReviewBody | None = None):
    user = current_user(request)
    extra = body.instructions if body else ""
    res = await asyncio.to_thread(trigger_loop_review, user, loop_id, extra)
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.post("/api/orchestrator/loops/{loop_id}/action")
async def api_loop_action(loop_id: str, body: LoopActionBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(
        loop_action,
        user,
        loop_id,
        body.action,
        mode=body.mode,
        feedback=body.feedback,
        instructions=body.instructions,
        cwd=body.cwd,
    )
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


# ---------------------------------------------------------------------------
# Merge Council (Mediator Box) routes
# ---------------------------------------------------------------------------

class CouncilCreateBody(BaseModel):
    name: str = ""
    deadlockPolicy: str = "human_tiebreak"
    maxRounds: int = 3
    authorVerify: bool = True
    instructions: str = ""


class CouncilUpdateBody(BaseModel):
    name: str | None = None
    deadlockPolicy: str | None = None
    maxRounds: int | None = None
    authorVerify: bool | None = None
    instructions: str | None = None


class CouncilSlotBody(BaseModel):
    sessionId: str = ""
    harness: str = ""
    role: str = ""


class CouncilResolveBody(BaseModel):
    optionId: str = ""
    customDecision: str = ""
    resumeDebate: bool = False


class CouncilActionBody(BaseModel):
    action: str


@router.get("/api/orchestrator/councils")
async def api_list_councils(request: Request):
    user = current_user(request)
    items = await asyncio.to_thread(list_merge_councils, user)
    return JSONResponse({"success": True, "councils": items})


@router.post("/api/orchestrator/councils")
async def api_create_council(body: CouncilCreateBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(
        create_merge_council,
        user,
        name=body.name,
        deadlock_policy=body.deadlockPolicy,
        max_rounds=body.maxRounds,
        instructions=body.instructions,
        author_verify=body.authorVerify,
    )
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.get("/api/orchestrator/councils/{council_id}")
async def api_get_council(council_id: str, request: Request):
    user = current_user(request)
    item = await asyncio.to_thread(get_merge_council, user, council_id)
    if not item:
        return JSONResponse({"success": False, "error": "Merge council not found"}, status_code=404)
    return JSONResponse({"success": True, "council": item})


@router.patch("/api/orchestrator/councils/{council_id}")
async def api_update_council(council_id: str, body: CouncilUpdateBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(
        update_merge_council,
        user,
        council_id,
        name=body.name,
        deadlock_policy=body.deadlockPolicy,
        max_rounds=body.maxRounds,
        instructions=body.instructions,
        author_verify=body.authorVerify,
    )
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.delete("/api/orchestrator/councils/{council_id}")
async def api_delete_council(council_id: str, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(delete_merge_council, user, council_id)
    return JSONResponse(res, status_code=200 if res.get("success") else 404)


class CouncilSlotUpdateBody(BaseModel):
    cwd: str | None = None
    role: str | None = None


@router.post("/api/orchestrator/councils/{council_id}/mediator")
async def api_set_council_mediator(council_id: str, body: CouncilSlotBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(set_council_mediator, user, council_id, body.sessionId, body.harness)
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.patch("/api/orchestrator/councils/{council_id}/mediator")
async def api_update_council_mediator(council_id: str, body: CouncilSlotUpdateBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(update_council_mediator_cwd, user, council_id, body.cwd or "")
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.post("/api/orchestrator/councils/{council_id}/members")
async def api_add_council_member(council_id: str, body: CouncilSlotBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(add_council_member, user, council_id, body.sessionId, body.harness, body.role)
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.patch("/api/orchestrator/councils/{council_id}/members/{member_id}")
async def api_update_council_member(council_id: str, member_id: str, body: CouncilSlotUpdateBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(
        update_council_member,
        user,
        council_id,
        member_id,
        cwd=body.cwd,
        role=body.role,
    )
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.delete("/api/orchestrator/councils/{council_id}/members/{member_id}")
async def api_remove_council_member(council_id: str, member_id: str, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(remove_council_member, user, council_id, member_id)
    return JSONResponse(res, status_code=200 if res.get("success") else 404)


@router.post("/api/orchestrator/councils/{council_id}/start")
async def api_start_council(council_id: str, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(start_merge_council, user, council_id)
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.post("/api/orchestrator/councils/{council_id}/resolve")
async def api_resolve_council(council_id: str, body: CouncilResolveBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(
        resolve_council_deadlock,
        user,
        council_id,
        option_id=body.optionId,
        custom_decision=body.customDecision,
        resume_debate=body.resumeDebate,
    )
    return JSONResponse(res, status_code=200 if res.get("success") else 400)


@router.post("/api/orchestrator/councils/{council_id}/action")
async def api_council_action(council_id: str, body: CouncilActionBody, request: Request):
    user = current_user(request)
    res = await asyncio.to_thread(council_action, user, council_id, body.action)
    return JSONResponse(res, status_code=200 if res.get("success") else 400)
