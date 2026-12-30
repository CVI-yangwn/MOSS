"""JSONL-based trajectory storage."""

import json
import os
import time

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "data", "trajectories")


def _ensure_dir():
    os.makedirs(DATA_DIR, exist_ok=True)


def append_event(session_id: str, event: dict):
    _ensure_dir()
    event.setdefault("ts", time.time())
    path = os.path.join(DATA_DIR, f"{session_id}.jsonl")
    with open(path, "a") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def read_events(session_id: str, last_n: int = 100) -> list[dict]:
    path = os.path.join(DATA_DIR, f"{session_id}.jsonl")
    if not os.path.isfile(path):
        return []
    lines = open(path).readlines()
    events = []
    for line in lines[-last_n:]:
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events
