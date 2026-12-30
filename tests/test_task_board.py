"""Tests for Task Board service layer — covers CRUD, lifecycle, workflows, and metrics."""

import json
import os
import tempfile
import pytest

# Patch data dir before importing task_board
_tmp = tempfile.mkdtemp()
os.environ["_TASK_BOARD_TEST_DIR"] = _tmp

import importlib
import moss.services.task_board as tb

@pytest.fixture(autouse=True)
def clean_state(tmp_path):
    """Reset storage files before each test."""
    tb._DATA_DIR = str(tmp_path)
    tb._TASKS_FILE = os.path.join(str(tmp_path), "tasks.jsonl")
    tb._WORKFLOWS_FILE = os.path.join(str(tmp_path), "workflows.jsonl")
    tb._METRICS_FILE = os.path.join(str(tmp_path), "metrics.jsonl")
    yield


# ─── Task CRUD ───────────────────────────────────────────────────────────────

class TestTaskCRUD:
    def test_create_task(self):
        task = tb.create_task(title="Fix bug", spec="Fix the login bug", creator="s1")
        assert task["id"]
        assert task["title"] == "Fix bug"
        assert task["status"] == "pending"
        assert task["creator"] == "s1"
        assert task["assignee"] is None

    def test_get_task(self):
        task = tb.create_task(title="T1", spec="spec", creator="s1")
        fetched = tb.get_task(task["id"])
        assert fetched["id"] == task["id"]
        assert fetched["title"] == "T1"

    def test_get_task_not_found(self):
        assert tb.get_task("nonexistent") is None

    def test_list_tasks_empty(self):
        assert tb.list_tasks() == []

    def test_list_tasks_with_filters(self):
        tb.create_task(title="A", spec="s", creator="s1", assignee_type="codex")
        tb.create_task(title="B", spec="s", creator="s2", assignee_type="claude-code")
        tb.create_task(title="C", spec="s", creator="s1", assignee_type="any")

        assert len(tb.list_tasks()) == 3
        assert len(tb.list_tasks(creator="s1")) == 2
        assert len(tb.list_tasks(assignee_type="codex")) == 1
        assert len(tb.list_tasks(assignee_type="claude-code")) == 1

    def test_list_tasks_limit(self):
        for i in range(10):
            tb.create_task(title=f"T{i}", spec="s", creator="s1")
        assert len(tb.list_tasks(limit=3)) == 3

    def test_delete_task(self):
        task = tb.create_task(title="Del", spec="s", creator="s1")
        assert tb.delete_task(task["id"]) is True
        assert tb.get_task(task["id"]) is None

    def test_delete_task_not_found(self):
        assert tb.delete_task("nonexistent") is False


# ─── Lifecycle ───────────────────────────────────────────────────────────────

class TestLifecycle:
    def test_claim_task(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        claimed = tb.claim_task(task["id"], "worker-1")
        assert claimed["status"] == "claimed"
        assert claimed["assignee"] == "worker-1"
        assert claimed["claimed_at"] is not None

    def test_claim_already_claimed(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "worker-1")
        assert tb.claim_task(task["id"], "worker-2") is None

    def test_start_task(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w1")
        started = tb.start_task(task["id"])
        assert started["status"] == "running"
        assert started["started_at"] is not None

    def test_start_unclaimed_task_fails(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        assert tb.start_task(task["id"]) is None

    def test_complete_task(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w1")
        completed = tb.complete_task(task["id"], "done!", ["file.py"])
        assert completed["status"] == "done"
        assert completed["result"] == "done!"
        assert completed["artifacts"] == ["file.py"]
        assert completed["completed_at"] is not None

    def test_complete_from_running(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w1")
        tb.start_task(task["id"])
        completed = tb.complete_task(task["id"], "result")
        assert completed["status"] == "done"

    def test_complete_pending_fails(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        assert tb.complete_task(task["id"], "r") is None

    def test_fail_task(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w1")
        failed = tb.fail_task(task["id"], "timeout")
        assert failed["status"] == "failed"
        assert failed["error"] == "timeout"

    def test_release_task(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w1")
        released = tb.release_task(task["id"])
        assert released["status"] == "pending"
        assert released["assignee"] is None
        assert released["claimed_at"] is None

    def test_release_pending_fails(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        assert tb.release_task(task["id"]) is None


# ─── Dependencies ────────────────────────────────────────────────────────────

class TestDependencies:
    def test_claim_blocked_by_dependency(self):
        t1 = tb.create_task(title="Dep", spec="s", creator="s1")
        t2 = tb.create_task(title="Blocked", spec="s", creator="s1", depends_on=[t1["id"]])
        # Cannot claim t2 while t1 is pending
        assert tb.claim_task(t2["id"], "w1") is None

    def test_claim_after_dependency_resolved(self):
        t1 = tb.create_task(title="Dep", spec="s", creator="s1")
        t2 = tb.create_task(title="Blocked", spec="s", creator="s1", depends_on=[t1["id"]])
        # Complete t1
        tb.claim_task(t1["id"], "w1")
        tb.complete_task(t1["id"], "done")
        # Now t2 should be claimable
        claimed = tb.claim_task(t2["id"], "w2")
        assert claimed is not None
        assert claimed["status"] == "claimed"

    def test_blocks_field_updated(self):
        t1 = tb.create_task(title="Dep", spec="s", creator="s1")
        tb.create_task(title="Blocked", spec="s", creator="s1", depends_on=[t1["id"]])
        # t1 should have blocks field pointing to t2
        t1_fresh = tb.get_task(t1["id"])
        assert len(t1_fresh["blocks"]) == 1


# ─── Workflows ───────────────────────────────────────────────────────────────

class TestFanOutWorkflow:
    def test_creates_parallel_tasks(self):
        wf = tb.create_workflow(
            template="fan-out",
            inputs=[{"spec": "Review A"}, {"spec": "Review B"}, {"spec": "Review C"}],
            creator="s1",
            steps=[{"assignee_type": "codex", "spec_template": "{spec}"}],
        )
        assert wf["template"] == "fan-out"
        assert len(wf["task_ids"]) == 3
        # All tasks should be pending and independent
        for tid in wf["task_ids"]:
            t = tb.get_task(tid)
            assert t["status"] == "pending"
            assert t["depends_on"] == []
            assert t["workflow_id"] == wf["id"]

    def test_workflow_completes_when_all_done(self):
        wf = tb.create_workflow(
            template="fan-out",
            inputs=[{"spec": "A"}, {"spec": "B"}],
            creator="s1",
        )
        for tid in wf["task_ids"]:
            tb.claim_task(tid, "w")
            tb.complete_task(tid, f"result-{tid[:4]}")
        # Workflow should be done
        wf_final = tb.get_workflow(wf["id"])
        assert wf_final["status"] == "done"
        assert wf_final["completed_at"] is not None
        assert "aggregated" in wf_final["step_results"]

    def test_progress_reporting(self):
        wf = tb.create_workflow(
            template="fan-out",
            inputs=[{"spec": "A"}, {"spec": "B"}, {"spec": "C"}],
            creator="s1",
        )
        progress = tb.get_workflow_progress(wf["id"])
        assert progress["total_tasks"] == 3
        assert progress["completed_pct"] == 0.0
        # Complete 2 of 3
        for tid in wf["task_ids"][:2]:
            tb.claim_task(tid, "w")
            tb.complete_task(tid, "ok")
        progress = tb.get_workflow_progress(wf["id"])
        assert progress["completed_pct"] == pytest.approx(66.7, abs=0.1)


class TestPipelineWorkflow:
    def test_creates_sequential_dependencies(self):
        wf = tb.create_workflow(
            template="pipeline",
            inputs=[],
            creator="s1",
            steps=[
                {"title": "Design", "spec": "Design API", "assignee_type": "claude-code"},
                {"title": "Implement", "spec": "Code it", "assignee_type": "codex"},
                {"title": "Review", "spec": "Review code", "assignee_type": "claude-code"},
            ],
        )
        assert len(wf["task_ids"]) == 3
        tasks = [tb.get_task(tid) for tid in wf["task_ids"]]
        # Step 0: no deps
        assert tasks[0]["depends_on"] == []
        # Step 1: depends on step 0
        assert tasks[1]["depends_on"] == [tasks[0]["id"]]
        # Step 2: depends on step 1
        assert tasks[2]["depends_on"] == [tasks[1]["id"]]

    def test_pipeline_unlocks_sequentially(self):
        wf = tb.create_workflow(
            template="pipeline",
            inputs=[],
            creator="s1",
            steps=[
                {"title": "S0", "spec": "s", "assignee_type": "any"},
                {"title": "S1", "spec": "s", "assignee_type": "any"},
            ],
        )
        t0, t1 = wf["task_ids"]
        # t1 blocked
        assert tb.claim_task(t1, "w") is None
        # Complete t0
        tb.claim_task(t0, "w")
        tb.complete_task(t0, "r0")
        # Now t1 claimable
        assert tb.claim_task(t1, "w") is not None


class TestPairReviewWorkflow:
    def test_creates_2_reviews_plus_reconcile(self):
        wf = tb.create_workflow(
            template="pair-review",
            inputs=[{"diff": "+new code"}],
            creator="s1",
        )
        assert len(wf["task_ids"]) == 3
        tasks = [tb.get_task(tid) for tid in wf["task_ids"]]
        # First two: no deps (parallel reviews)
        assert tasks[0]["depends_on"] == []
        assert tasks[1]["depends_on"] == []
        # Third: depends on first two
        assert set(tasks[2]["depends_on"]) == {tasks[0]["id"], tasks[1]["id"]}

    def test_reconcile_blocked_until_reviews_done(self):
        wf = tb.create_workflow(
            template="pair-review",
            inputs=[{"diff": "x"}],
            creator="s1",
        )
        t0, t1, t2 = wf["task_ids"]
        # Reconcile blocked
        assert tb.claim_task(t2, "w") is None
        # Complete both reviews
        tb.claim_task(t0, "w1")
        tb.complete_task(t0, "LGTM")
        tb.claim_task(t1, "w2")
        tb.complete_task(t1, "Needs fix on line 5")
        # Now reconcile is claimable
        assert tb.claim_task(t2, "w3") is not None


# ─── Metrics ─────────────────────────────────────────────────────────────────

class TestMetrics:
    def test_metric_recorded_on_complete(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w1")
        tb.complete_task(task["id"], "result")
        metrics = tb.get_metrics()
        assert len(metrics) == 1
        assert metrics[0]["task_id"] == task["id"]
        assert metrics[0]["success"] is True
        assert metrics[0]["duration_sec"] >= 0

    def test_metric_recorded_on_fail(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w1")
        tb.fail_task(task["id"], "oops")
        metrics = tb.get_metrics()
        assert len(metrics) == 1
        assert metrics[0]["success"] is False

    def test_stats_aggregation(self):
        for i in range(5):
            t = tb.create_task(title=f"T{i}", spec="s", creator="s1")
            tb.claim_task(t["id"], "w")
            if i < 4:
                tb.complete_task(t["id"], "ok")
            else:
                tb.fail_task(t["id"], "err")
        stats = tb.get_stats()
        assert stats["total_tasks"] == 5
        assert stats["success_rate"] == 80.0

    def test_stats_by_template(self):
        # Standalone task
        t = tb.create_task(title="Solo", spec="s", creator="s1")
        tb.claim_task(t["id"], "w")
        tb.complete_task(t["id"], "ok")
        # Workflow task
        wf = tb.create_workflow(template="fan-out", inputs=[{"spec": "x"}], creator="s1")
        tb.claim_task(wf["task_ids"][0], "w")
        tb.complete_task(wf["task_ids"][0], "ok")

        stats = tb.get_stats()
        assert "standalone" in stats["by_template"]
        assert "fan-out" in stats["by_template"]

    def test_metrics_filter_by_workflow(self):
        wf = tb.create_workflow(template="fan-out", inputs=[{"spec": "a"}, {"spec": "b"}], creator="s1")
        for tid in wf["task_ids"]:
            tb.claim_task(tid, "w")
            tb.complete_task(tid, "ok")
        # Also a standalone
        t = tb.create_task(title="Other", spec="s", creator="s1")
        tb.claim_task(t["id"], "w")
        tb.complete_task(t["id"], "ok")

        all_metrics = tb.get_metrics()
        assert len(all_metrics) == 3
        wf_metrics = tb.get_metrics(workflow_id=wf["id"])
        assert len(wf_metrics) == 2


# ─── Edge Cases ──────────────────────────────────────────────────────────────

class TestEdgeCases:
    def test_double_complete_fails(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w")
        tb.complete_task(task["id"], "first")
        assert tb.complete_task(task["id"], "second") is None

    def test_claim_done_task_fails(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w")
        tb.complete_task(task["id"], "done")
        assert tb.claim_task(task["id"], "w2") is None

    def test_fail_pending_task_fails(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        assert tb.fail_task(task["id"], "err") is None

    def test_release_and_reclaim(self):
        task = tb.create_task(title="T", spec="s", creator="s1")
        tb.claim_task(task["id"], "w1")
        tb.release_task(task["id"])
        claimed = tb.claim_task(task["id"], "w2")
        assert claimed["assignee"] == "w2"

    def test_workflow_not_found(self):
        assert tb.get_workflow("fake") is None
        progress = tb.get_workflow_progress("fake")
        assert "error" in progress
