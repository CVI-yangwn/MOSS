"""Experience API — signal stats and trajectory access."""

import os
from collections import Counter

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..experience.store import DATA_DIR, read_events
from ..experience.distiller import run_distill

router = APIRouter()


@router.get("/api/experience/signals")
async def list_signals(session_id: str = "", limit: int = 50):
    if session_id:
        events = read_events(session_id, last_n=500)
        signals = [e["signal"] for e in events if e.get("type") == "signal" and "signal" in e]
        return JSONResponse({"session_id": session_id, "signals": signals[-limit:], "total": len(signals)})

    # Aggregate across all sessions
    stats: Counter = Counter()
    sessions_with_signals = 0
    try:
        files = [f for f in os.listdir(DATA_DIR) if f.endswith(".jsonl")]
    except FileNotFoundError:
        files = []
    for fname in files:
        events = read_events(fname.replace(".jsonl", ""), last_n=200)
        session_signals = [e["signal"] for e in events if e.get("type") == "signal" and "signal" in e]
        if session_signals:
            sessions_with_signals += 1
            for s in session_signals:
                stats[s.get("type", "unknown")] += 1
    return JSONResponse({"stats": dict(stats), "sessions_with_signals": sessions_with_signals, "total_sessions": len(files)})


@router.get("/api/experience/trajectories")
async def list_trajectories():
    try:
        files = sorted(os.listdir(DATA_DIR), key=lambda f: os.path.getmtime(os.path.join(DATA_DIR, f)), reverse=True)
    except FileNotFoundError:
        files = []
    result = []
    for f in files[:50]:
        if not f.endswith(".jsonl"):
            continue
        path = os.path.join(DATA_DIR, f)
        result.append({"session_id": f.replace(".jsonl", ""), "size": os.path.getsize(path), "mtime": os.path.getmtime(path)})
    return JSONResponse(result)


@router.post("/api/experience/distill")
async def distill(dry_run: bool = True):
    import asyncio
    summary = await asyncio.to_thread(run_distill, dry_run)
    return JSONResponse(summary)
