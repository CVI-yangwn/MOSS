"""Rules API — unified CRUD + match + stats for heuristic rules."""

import asyncio

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..services import rules as rules_svc

router = APIRouter(tags=["rules"])


class RuleCreate(BaseModel):
    pattern: str
    strategy: str
    source: str = ""
    confidence: float = 0.5
    tags: list[str] = []
    id: str | None = None
    deduplicate: bool = True


class RuleUpdate(BaseModel):
    pattern: str | None = None
    strategy: str | None = None
    confidence: float | None = None
    source: str | None = None
    tags: list[str] | None = None
    active: bool | None = None


class MatchRequest(BaseModel):
    query: str
    top_k: int = 5
    source_filter: str | None = None


class OutcomeRequest(BaseModel):
    rule_id: str
    success: bool


class PruneRequest(BaseModel):
    min_confidence: float = 0.3
    min_usage: int = 3


@router.get("/api/rules")
async def list_rules(
    source: str | None = None,
    active: bool | None = None,
    limit: int = Query(default=100, le=1000),
    offset: int = 0,
):
    all_rules = await asyncio.to_thread(rules_svc.load_all)
    if source is not None:
        all_rules = [r for r in all_rules if r.get("source", "") == source]
    if active is not None:
        all_rules = [r for r in all_rules if r.get("active", True) == active]
    total = len(all_rules)
    page = all_rules[offset:offset + limit]
    return JSONResponse({"total": total, "rules": page})


@router.get("/api/rules/stats")
async def stats(source: str | None = None):
    result = await asyncio.to_thread(rules_svc.get_stats, source)
    return JSONResponse(result)


@router.get("/api/rules/compiled")
async def compiled(
    query: str = Query(...),
    max_rules: int = 5,
    source_filter: str | None = None,
):
    result = await asyncio.to_thread(rules_svc.compile_for_prompt, query, max_rules, source_filter)
    return JSONResponse({"compiled": result})


@router.get("/api/rules/{rule_id}")
async def get_rule(rule_id: str):
    rule = await asyncio.to_thread(rules_svc.get_rule, rule_id)
    if rule is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(rule)


@router.post("/api/rules")
async def create_rule(body: RuleCreate):
    rule = await asyncio.to_thread(
        rules_svc.add_rule,
        pattern=body.pattern,
        strategy=body.strategy,
        source=body.source,
        confidence=body.confidence,
        tags=body.tags,
        rule_id=body.id,
        deduplicate=body.deduplicate,
    )
    if rule is None:
        return JSONResponse({"error": "duplicate rule (>70% token overlap)"}, status_code=409)
    return JSONResponse(rule, status_code=201)


@router.put("/api/rules/{rule_id}")
async def update_rule(rule_id: str, body: RuleUpdate):
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    if not updates:
        return JSONResponse({"error": "no fields to update"}, status_code=400)
    rule = await asyncio.to_thread(rules_svc.update_rule, rule_id, updates)
    if rule is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(rule)


@router.delete("/api/rules/{rule_id}")
async def delete_rule(rule_id: str, hard: bool = False):
    ok = await asyncio.to_thread(rules_svc.delete_rule, rule_id, hard)
    if not ok:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({"deleted": True})


@router.post("/api/rules/match")
async def match(body: MatchRequest):
    results = await asyncio.to_thread(rules_svc.match_rules, body.query, body.top_k, body.source_filter)
    return JSONResponse({"matches": results, "count": len(results)})


@router.post("/api/rules/record-outcome")
async def record_outcome(body: OutcomeRequest):
    ok = await asyncio.to_thread(rules_svc.record_outcome, body.rule_id, body.success)
    if not ok:
        return JSONResponse({"error": "rule not found"}, status_code=404)
    return JSONResponse({"updated": True})


@router.post("/api/rules/prune")
async def prune(body: PruneRequest):
    count = await asyncio.to_thread(rules_svc.prune_rules, body.min_confidence, body.min_usage)
    return JSONResponse({"pruned": count})
