import json, os, glob
from pathlib import Path

def load_jsonl(path, limit=None):
    if not os.path.isfile(path):
        return []
    results = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                results.append(json.loads(line))
            except json.JSONDecodeError:
                continue
            if limit and len(results) >= limit:
                break
    return results

def append_jsonl(path, record):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

def find_session_jsonl(session_id):
    projects_dir = os.path.expanduser("~/.claude/projects")
    for jf in glob.glob(f"{projects_dir}/*/{session_id}.jsonl"):
        return jf
    return None
