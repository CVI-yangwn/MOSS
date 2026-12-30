"""Task Board — cross-session task delegation and workflow orchestration.

Storage: persist/task_board/tasks.jsonl
Workflow instances: persist/task_board/workflows.jsonl
Metrics: persist/task_board/metrics.jsonl
"""

import json
import os
import uuid
from datetime import datetime, timezone
from typing import Optional

_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "persist", "task_board")
_TASKS_FILE = os.path.join(_DATA_DIR, "tasks.jsonl")
_WORKFLOWS_FILE = os.path.join(_DATA_DIR, "workflows.jsonl")
_METRICS_FILE = os.path.join(_DATA_DIR, "metrics.jsonl")

os.makedirs(_DATA_DIR, exist_ok=True)

VALID_STATUSES = {"pending", "claimed", "running", "done", "failed", "cancelled"}
VALID_ASSIGNEE_TYPES = {"claude-code", "codex", "any"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_jsonl(path: str) -> list[dict]:
    if not os.path.isfile(path):
        return []
    entries = []
    with open(path, "r") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return entries


def _save_jsonl(path: str, entries: list[dict]):
    with open(path, "w") as f:
        for entry in entries:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _append_jsonl(path: str, entry: dict):
    with open(path, "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# ─── Task CRUD ───────────────────────────────────────────────────────────────

def create_task(
    title: str,
    spec: str,
    creator: str,
    assignee_type: str = "any",
    depends_on: Optional[list[str]] = None,
    workflow_id: Optional[str] = None,
    workflow_step: Optional[int] = None,
    ttl: int = 3600,
    metadata: Optional[dict] = None,
    auto_route: bool = False,
    race_count: int = 0,
) -> dict:
    task = {
        "id": str(uuid.uuid4()),
        "title": title,
        "spec": spec,
        "status": "pending",
        "creator": creator,
        "assignee": None,
        "assignee_type": assignee_type,
        "depends_on": depends_on or [],
        "blocks": [],
        "workflow_id": workflow_id,
        "workflow_step": workflow_step,
        "result": None,
        "artifacts": [],
        "error": None,
        "created_at": _now(),
        "claimed_at": None,
        "started_at": None,
        "completed_at": None,
        "ttl": ttl,
        "metadata": metadata or {},
    }
    # Update blocks for dependency tasks
    if depends_on:
        tasks = _load_jsonl(_TASKS_FILE)
        changed = False
        for t in tasks:
            if t["id"] in depends_on:
                if task["id"] not in t.get("blocks", []):
                    t.setdefault("blocks", []).append(task["id"])
                    changed = True
        if changed:
            _save_jsonl(_TASKS_FILE, tasks)
    _append_jsonl(_TASKS_FILE, task)

    # Direct mode: create a new session ONLY when explicitly requested (from UI with create_session=true)
    if not auto_route and race_count < 2 and not depends_on and not workflow_id and metadata and metadata.get("create_session"):
        try:
            from ..sessions.tmux_launch import create_tmux_session
            import time as _time
            import subprocess
            session_name = metadata.get("session_name") if metadata and metadata.get("session_name") else f"task-{task['id'][:8]}"
            work_dir = (metadata.get("work_dir") if metadata and metadata.get("work_dir") else "") or os.path.expanduser("~")
            result = create_tmux_session(session_name, work_dir)
            if result.get("success"):
                ready = False
                for _ in range(20):
                    _time.sleep(5)
                    try:
                        out = subprocess.run(
                            ["tmux", "capture-pane", "-t", session_name, "-p", "-S", "-10"],
                            capture_output=True, text=True, timeout=3,
                        )
                        content = out.stdout
                        if "trust" in content.lower() and "Enter to confirm" in content:
                            subprocess.run(["tmux", "send-keys", "-t", session_name, "Enter"], timeout=3)
                            _time.sleep(3)
                            continue
                        if "❯" in content and "trust" not in content.lower():
                            ready = True
                            break
                    except Exception:
                        pass
                if ready:
                    msg = f"{title}\n\n{spec}"
                    subprocess.run(["tmux", "send-keys", "-t", session_name, msg], timeout=5)
                    _time.sleep(0.5)
                    subprocess.run(["tmux", "send-keys", "-t", session_name, "Enter"], timeout=5)
                    task["status"] = "claimed"
                    task["assignee"] = session_name
                    _update_task(task["id"], {"status": "claimed", "assignee": session_name, "claimed_at": _now()})
        except Exception as e:
            task["metadata"]["create_error"] = str(e)

    # Race mode: spawn N sessions doing the same task in parallel
    if race_count >= 2 and not depends_on:
        task["metadata"]["race"] = {"count": race_count, "sessions": [], "winner": None}
        try:
            from ..sessions.tmux_launch import create_tmux_session
            import time as _time
            import subprocess

            for i in range(race_count):
                sname = f"race-{task['id'][:6]}-{i}"
                result = create_tmux_session(sname, os.path.expanduser("~"))
                if not result.get("success"):
                    continue
                # Wait for ready (poll ❯, auto-confirm trust)
                ready = False
                for _ in range(20):
                    _time.sleep(5)
                    try:
                        out = subprocess.run(
                            ["tmux", "capture-pane", "-t", sname, "-p", "-S", "-10"],
                            capture_output=True, text=True, timeout=3,
                        )
                        content = out.stdout
                        if "trust" in content.lower() and "Enter to confirm" in content:
                            subprocess.run(["tmux", "send-keys", "-t", sname, "Enter"], timeout=3)
                            _time.sleep(3)
                            continue
                        if "❯" in content and "trust" not in content.lower():
                            ready = True
                            break
                    except Exception:
                        pass
                if ready:
                    subprocess.run(["tmux", "send-keys", "-t", sname, f"{title}\n\n{spec}"], timeout=5)
                    subprocess.run(["tmux", "send-keys", "-t", sname, "Enter"], timeout=5)
                    task["metadata"]["race"]["sessions"].append(sname)

            if task["metadata"]["race"]["sessions"]:
                task["status"] = "racing"
                _update_task(task["id"], {"status": "racing", "metadata": task["metadata"]})
        except Exception as e:
            task["metadata"]["race_error"] = str(e)

    return task


def get_task(task_id: str) -> Optional[dict]:
    for t in _load_jsonl(_TASKS_FILE):
        if t["id"] == task_id:
            return t
    return None


def list_tasks(
    status: Optional[str] = None,
    assignee_type: Optional[str] = None,
    creator: Optional[str] = None,
    workflow_id: Optional[str] = None,
    limit: int = 50,
) -> list[dict]:
    tasks = _load_jsonl(_TASKS_FILE)
    if status:
        tasks = [t for t in tasks if t["status"] == status]
    if assignee_type:
        tasks = [t for t in tasks if t.get("assignee_type") == assignee_type]
    if creator:
        tasks = [t for t in tasks if t.get("creator") == creator]
    if workflow_id:
        tasks = [t for t in tasks if t.get("workflow_id") == workflow_id]
    return tasks[-limit:]


def delete_task(task_id: str) -> bool:
    tasks = _load_jsonl(_TASKS_FILE)
    original_len = len(tasks)
    tasks = [t for t in tasks if t["id"] != task_id]
    if len(tasks) < original_len:
        _save_jsonl(_TASKS_FILE, tasks)
        return True
    return False


def _update_task(task_id: str, updates: dict) -> Optional[dict]:
    tasks = _load_jsonl(_TASKS_FILE)
    for i, t in enumerate(tasks):
        if t["id"] == task_id:
            t.update(updates)
            tasks[i] = t
            _save_jsonl(_TASKS_FILE, tasks)
            return t
    return None


# ─── Lifecycle ───────────────────────────────────────────────────────────────

def claim_task(task_id: str, session_id: str) -> Optional[dict]:
    task = get_task(task_id)
    if not task or task["status"] != "pending":
        return None
    # Check dependencies resolved
    if task.get("depends_on"):
        all_tasks = _load_jsonl(_TASKS_FILE)
        dep_map = {t["id"]: t for t in all_tasks}
        for dep_id in task["depends_on"]:
            dep = dep_map.get(dep_id)
            if dep and dep["status"] != "done":
                return None
    return _update_task(task_id, {
        "status": "claimed",
        "assignee": session_id,
        "claimed_at": _now(),
    })


def start_task(task_id: str) -> Optional[dict]:
    task = get_task(task_id)
    if not task or task["status"] != "claimed":
        return None
    return _update_task(task_id, {
        "status": "running",
        "started_at": _now(),
    })


def complete_task(task_id: str, result: str, artifacts: Optional[list[str]] = None) -> Optional[dict]:
    task = get_task(task_id)
    if not task or task["status"] not in ("claimed", "running"):
        return None
    updated = _update_task(task_id, {
        "status": "done",
        "result": result,
        "artifacts": artifacts or [],
        "completed_at": _now(),
    })
    if updated:
        _record_metric(updated, success=True)
        _check_workflow_progress(updated)
    return updated


def fail_task(task_id: str, error: str) -> Optional[dict]:
    task = get_task(task_id)
    if not task or task["status"] not in ("claimed", "running"):
        return None
    updated = _update_task(task_id, {
        "status": "failed",
        "error": error,
        "completed_at": _now(),
    })
    if updated:
        _record_metric(updated, success=False)
    return updated


def release_task(task_id: str) -> Optional[dict]:
    task = get_task(task_id)
    if not task or task["status"] not in ("claimed", "running"):
        return None
    return _update_task(task_id, {
        "status": "pending",
        "assignee": None,
        "claimed_at": None,
        "started_at": None,
    })


# ─── Workflow Engine ─────────────────────────────────────────────────────────

WORKFLOW_TEMPLATES = {
    "fan-out": {
        "description": "Parallel execution of the same template across multiple inputs",
        "steps": [{"fan_out": True, "aggregate": "concat"}],
    },
    "pipeline": {
        "description": "Sequential steps where each step's output feeds the next",
        "steps": [],  # defined per-instance
    },
    "pair-review": {
        "description": "Two independent reviews followed by reconciliation",
        "steps": [
            {"fan_out_count": 2, "aggregate": "concat"},
            {"depends_on_step": 0, "aggregate": "vote"},
        ],
    },
}


def create_workflow(
    template: str,
    inputs: list[dict],
    creator: str,
    steps: Optional[list[dict]] = None,
) -> dict:
    """Create a workflow instance with tasks.

    For fan-out: inputs = [{"file_path": "...", "context": "..."}, ...]
    For pipeline: steps = [{"spec": "...", "assignee_type": "..."}, ...]
    For pair-review: inputs = [{"diff": "..."}]
    """
    workflow = {
        "id": str(uuid.uuid4()),
        "template": template,
        "status": "running",
        "creator": creator,
        "created_at": _now(),
        "completed_at": None,
        "task_ids": [],
        "step_results": {},
        "metadata": {},
    }

    if template == "fan-out":
        task_ids = _create_fan_out_tasks(workflow, inputs, steps, creator)
        workflow["task_ids"] = task_ids
    elif template == "pipeline":
        task_ids = _create_pipeline_tasks(workflow, steps or [], creator)
        workflow["task_ids"] = task_ids
    elif template == "pair-review":
        task_ids = _create_pair_review_tasks(workflow, inputs, creator)
        workflow["task_ids"] = task_ids

    _append_jsonl(_WORKFLOWS_FILE, workflow)
    return workflow


def _create_fan_out_tasks(workflow: dict, inputs: list[dict], steps: Optional[list[dict]], creator: str) -> list[str]:
    task_ids = []
    step_cfg = (steps or [{}])[0] if steps else {}
    assignee_type = step_cfg.get("assignee_type", "codex")
    spec_template = step_cfg.get("spec_template", "{spec}")

    for inp in inputs:
        spec = spec_template
        for k, v in inp.items():
            spec = spec.replace(f"{{{k}}}", str(v))
        task = create_task(
            title=inp.get("title", f"Fan-out: {workflow['id'][:8]}"),
            spec=spec if spec != spec_template else json.dumps(inp, ensure_ascii=False),
            creator=creator,
            assignee_type=assignee_type,
            workflow_id=workflow["id"],
            workflow_step=0,
        )
        task_ids.append(task["id"])
    return task_ids


def _create_pipeline_tasks(workflow: dict, steps: list[dict], creator: str) -> list[str]:
    task_ids = []
    prev_id = None
    for i, step in enumerate(steps):
        depends = [prev_id] if prev_id else []
        task = create_task(
            title=step.get("title", f"Pipeline step {i}"),
            spec=step.get("spec", ""),
            creator=creator,
            assignee_type=step.get("assignee_type", "any"),
            depends_on=depends,
            workflow_id=workflow["id"],
            workflow_step=i,
        )
        task_ids.append(task["id"])
        prev_id = task["id"]
    return task_ids


def _create_pair_review_tasks(workflow: dict, inputs: list[dict], creator: str) -> list[str]:
    task_ids = []
    review_ids = []
    spec_content = inputs[0] if inputs else {}
    spec_str = json.dumps(spec_content, ensure_ascii=False)

    # Two parallel review tasks
    for i in range(2):
        task = create_task(
            title=f"Pair review {i+1}",
            spec=f"Review independently:\n{spec_str}",
            creator=creator,
            assignee_type="any",
            workflow_id=workflow["id"],
            workflow_step=0,
        )
        task_ids.append(task["id"])
        review_ids.append(task["id"])

    # Reconciliation task depends on both reviews
    reconcile = create_task(
        title="Reconcile reviews",
        spec="Reconcile the two independent reviews and produce a final verdict.",
        creator=creator,
        assignee_type="claude-code",
        depends_on=review_ids,
        workflow_id=workflow["id"],
        workflow_step=1,
    )
    task_ids.append(reconcile["id"])
    return task_ids


def get_workflow(workflow_id: str) -> Optional[dict]:
    for w in _load_jsonl(_WORKFLOWS_FILE):
        if w["id"] == workflow_id:
            return w
    return None


def list_workflows(limit: int = 20) -> list[dict]:
    return _load_jsonl(_WORKFLOWS_FILE)[-limit:]


def get_workflow_progress(workflow_id: str) -> dict:
    workflow = get_workflow(workflow_id)
    if not workflow:
        return {"error": "not found"}
    tasks = [t for t in _load_jsonl(_TASKS_FILE) if t.get("workflow_id") == workflow_id]
    total = len(tasks)
    by_status = {}
    for t in tasks:
        by_status[t["status"]] = by_status.get(t["status"], 0) + 1
    return {
        "workflow_id": workflow_id,
        "template": workflow.get("template"),
        "status": workflow.get("status"),
        "total_tasks": total,
        "by_status": by_status,
        "completed_pct": round(by_status.get("done", 0) / max(total, 1) * 100, 1),
    }


def _check_workflow_progress(completed_task: dict):
    """Check if a workflow is fully done after a task completes."""
    wf_id = completed_task.get("workflow_id")
    if not wf_id:
        return
    tasks = [t for t in _load_jsonl(_TASKS_FILE) if t.get("workflow_id") == wf_id]
    all_done = all(t["status"] in ("done", "failed", "cancelled") for t in tasks)
    if all_done:
        workflows = _load_jsonl(_WORKFLOWS_FILE)
        for w in workflows:
            if w["id"] == wf_id:
                w["status"] = "done"
                w["completed_at"] = _now()
                # Aggregate results
                results = [t.get("result", "") for t in tasks if t["status"] == "done"]
                w["step_results"] = {"aggregated": "\n---\n".join(filter(None, results))}
                break
        _save_jsonl(_WORKFLOWS_FILE, workflows)


# ─── Codex Adapter ───────────────────────────────────────────────────────────

class CodexAdapter:
    """Submits tasks to Codex CLI (`codex exec`) and polls results."""

    def __init__(self):
        self._active: dict[str, dict] = {}  # task_id -> {"pid": int, "out_file": str}

    def can_submit(self) -> bool:
        import shutil
        return shutil.which("codex") is not None

    def submit(self, task: dict) -> Optional[str]:
        """Submit task to codex exec. Returns PID string or None on failure."""
        import subprocess

        spec = task.get("spec", "")
        task_id = task["id"]
        cwd = task.get("metadata", {}).get("cwd", os.path.expanduser("~"))

        out_file = os.path.join(_DATA_DIR, f"codex_out_{task_id[:8]}.txt")
        start_task(task_id)

        try:
            cmd = [
                "codex", "exec",
                "-s", "workspace-write",
                "-o", out_file,
                "--",
                spec,
            ]
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=subprocess.DEVNULL,
                stderr=open(os.path.join(_DATA_DIR, f"codex_err_{task_id[:8]}.log"), "w"),
            )
            self._active[task_id] = {"pid": proc.pid, "out_file": out_file}
            return str(proc.pid)
        except Exception as e:
            fail_task(task_id, str(e))
            return None

    def poll(self, task_id: str) -> Optional[str]:
        """Check if codex task is done. Returns result text or None if still running."""
        info = self._active.get(task_id)
        if not info:
            return None
        # Check if process still alive
        try:
            os.kill(info["pid"], 0)
            return None  # still running
        except OSError:
            pass  # process exited
        out_file = info["out_file"]
        if os.path.isfile(out_file):
            with open(out_file, "r") as f:
                result = f.read().strip()
        else:
            result = ""
        del self._active[task_id]
        if not result:
            # Check stderr for error info
            err_file = os.path.join(_DATA_DIR, f"codex_err_{task_id[:8]}.log")
            err = ""
            if os.path.isfile(err_file):
                with open(err_file) as f:
                    err = f.read().strip()
            return f"[codex completed with no output]\n{err}" if err else "[codex completed with no output]"
        return result

    def poll_all(self):
        """Poll all active codex tasks and update their status."""
        for task_id in list(self._active.keys()):
            result = self.poll(task_id)
            if result is not None:
                if "[codex completed with no output]" in result and "error" in result.lower():
                    fail_task(task_id, result)
                else:
                    complete_task(task_id, result)


codex_adapter = CodexAdapter()


# ─── Metrics ─────────────────────────────────────────────────────────────────

def _record_metric(task: dict, success: bool):
    created = datetime.fromisoformat(task["created_at"])
    completed = datetime.fromisoformat(task["completed_at"])
    duration = (completed - created).total_seconds()

    claimed_at = task.get("claimed_at")
    started_at = task.get("started_at")
    wait_time = 0
    if claimed_at:
        wait_time = (datetime.fromisoformat(claimed_at) - created).total_seconds()

    metric = {
        "task_id": task["id"],
        "workflow_id": task.get("workflow_id"),
        "template": None,
        "assignee_type": task.get("assignee_type"),
        "success": success,
        "duration_sec": round(duration, 1),
        "wait_time_sec": round(wait_time, 1),
        "recorded_at": _now(),
    }
    # Get workflow template if applicable
    if task.get("workflow_id"):
        wf = get_workflow(task["workflow_id"])
        if wf:
            metric["template"] = wf.get("template")

    _append_jsonl(_METRICS_FILE, metric)


def get_metrics(workflow_id: Optional[str] = None, limit: int = 100) -> list[dict]:
    metrics = _load_jsonl(_METRICS_FILE)
    if workflow_id:
        metrics = [m for m in metrics if m.get("workflow_id") == workflow_id]
    return metrics[-limit:]


def get_stats() -> dict:
    metrics = _load_jsonl(_METRICS_FILE)
    if not metrics:
        return {"total_tasks": 0}

    total = len(metrics)
    succeeded = sum(1 for m in metrics if m["success"])
    durations = [m["duration_sec"] for m in metrics]
    wait_times = [m["wait_time_sec"] for m in metrics]

    by_template = {}
    for m in metrics:
        tmpl = m.get("template") or "standalone"
        if tmpl not in by_template:
            by_template[tmpl] = {"total": 0, "succeeded": 0, "avg_duration": 0, "durations": []}
        by_template[tmpl]["total"] += 1
        if m["success"]:
            by_template[tmpl]["succeeded"] += 1
        by_template[tmpl]["durations"].append(m["duration_sec"])

    for tmpl, data in by_template.items():
        data["avg_duration"] = round(sum(data["durations"]) / len(data["durations"]), 1)
        data["success_rate"] = round(data["succeeded"] / max(data["total"], 1) * 100, 1)
        del data["durations"]

    return {
        "total_tasks": total,
        "success_rate": round(succeeded / total * 100, 1),
        "avg_duration_sec": round(sum(durations) / total, 1),
        "avg_wait_sec": round(sum(wait_times) / total, 1),
        "by_template": by_template,
        "by_assignee_type": _count_by(metrics, "assignee_type"),
    }


def _count_by(metrics: list[dict], key: str) -> dict:
    counts = {}
    for m in metrics:
        v = m.get(key) or "unknown"
        counts[v] = counts.get(v, 0) + 1
    return counts
