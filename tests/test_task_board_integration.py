"""Integration tests — hit the real HTTP API and simulate multi-session scenarios.

Run with: pytest tests/test_task_board_integration.py -v
Requires MOSS running on the port discovered by moss_port.sh.
"""

import json
import os
import subprocess
import time
import pytest
import httpx

def _discover_moss_url() -> str:
    """Discover MOSS URL dynamically."""
    for port in (8603, 8602, 8601):
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/api/tasks/stats", timeout=2)
            if r.status_code == 200:
                return f"http://127.0.0.1:{port}"
        except httpx.ConnectError:
            continue
    pytest.skip("MOSS not running")

@pytest.fixture(scope="module")
def api():
    """HTTP client pointed at live MOSS."""
    url = _discover_moss_url()
    with httpx.Client(base_url=url, timeout=10) as client:
        yield client


@pytest.fixture
def cleanup_tasks(api):
    """Track and cleanup tasks created during a test."""
    created_ids = []
    yield created_ids
    for tid in created_ids:
        api.delete(f"/api/tasks/{tid}")


# ─── Scenario 1: Session delegates work to another session ───────────────────

class TestCrossSessionDelegation:
    """
    Real scenario: TriMinistryOS session creates a task,
    nezha session discovers and claims it, completes it,
    TriMinistryOS retrieves the result.
    """

    def test_full_delegation_flow(self, api, cleanup_tasks):
        # === Act as TriMinistryOS: create a task ===
        r = api.post("/api/tasks", json={
            "title": "Analyze error logs in nezha",
            "spec": "Check /var/log/nezha/error.log for recurring patterns in the last 24h. "
                    "Report top 3 error categories with counts.",
            "creator": "tmos-session-abc123",
            "assignee_type": "claude-code",
        })
        assert r.status_code == 200
        task = r.json()
        cleanup_tasks.append(task["id"])
        assert task["status"] == "pending"

        # === Act as nezha: poll for available work ===
        r = api.get("/api/tasks/poll", params={"assignee_type": "claude-code"})
        assert r.status_code == 200
        available = r.json()
        my_task = next((t for t in available if t["id"] == task["id"]), None)
        assert my_task is not None, "Task should be visible to claude-code sessions"

        # === Act as nezha: claim it ===
        r = api.post(f"/api/tasks/{task['id']}/claim", json={"session_id": "nezha-session-xyz"})
        assert r.status_code == 200
        assert r.json()["assignee"] == "nezha-session-xyz"

        # === Verify: task no longer in poll results ===
        r = api.get("/api/tasks/poll")
        available_after = r.json()
        assert not any(t["id"] == task["id"] for t in available_after)

        # === Act as nezha: do work and complete ===
        r = api.post(f"/api/tasks/{task['id']}/complete", json={
            "result": "Top 3 errors:\n1. ConnectionTimeout (142 occurrences)\n"
                      "2. AuthFailure (89 occurrences)\n3. DiskFull (23 occurrences)",
            "artifacts": ["/tmp/nezha_error_analysis.json"],
        })
        assert r.status_code == 200
        assert r.json()["status"] == "done"

        # === Act as TriMinistryOS: check result ===
        r = api.get(f"/api/tasks/{task['id']}")
        assert r.status_code == 200
        result_task = r.json()
        assert result_task["status"] == "done"
        assert "ConnectionTimeout" in result_task["result"]
        assert result_task["artifacts"] == ["/tmp/nezha_error_analysis.json"]


# ─── Scenario 2: Fan-out code review with Codex ─────────────────────────────

class TestFanOutCodeReview:
    """
    Real scenario: A session wants 5 files reviewed.
    Creates a fan-out workflow targeting codex.
    Simulates codex completing each one.
    Verifies aggregated results.
    """

    def test_fan_out_review(self, api, cleanup_tasks):
        files_to_review = [
            {"title": "Review auth.py", "spec": "Review auth.py for security issues. Check for: SQL injection, hardcoded secrets, missing input validation."},
            {"title": "Review db.py", "spec": "Review db.py for: connection leaks, missing transactions, N+1 queries."},
            {"title": "Review api.py", "spec": "Review api.py for: missing rate limiting, improper error exposure, CORS issues."},
            {"title": "Review cache.py", "spec": "Review cache.py for: cache invalidation bugs, thundering herd, key collision."},
            {"title": "Review queue.py", "spec": "Review queue.py for: message loss scenarios, retry storms, poison pills."},
        ]

        # Create workflow
        r = api.post("/api/workflows", json={
            "template": "fan-out",
            "inputs": files_to_review,
            "creator": "tmos-session",
            "steps": [{"assignee_type": "codex", "spec_template": "{spec}"}],
        })
        assert r.status_code == 200
        wf = r.json()
        assert len(wf["task_ids"]) == 5
        for tid in wf["task_ids"]:
            cleanup_tasks.append(tid)

        # Check progress: 0%
        r = api.get(f"/api/workflows/{wf['id']}/progress")
        assert r.json()["completed_pct"] == 0.0

        # Simulate codex completing each task
        review_results = [
            "auth.py: CRITICAL - hardcoded JWT secret on line 42. Move to env var.",
            "db.py: WARNING - connection not closed in error path at line 78.",
            "api.py: MEDIUM - no rate limiting on /api/login endpoint.",
            "cache.py: LOW - consider adding jitter to TTL to avoid thundering herd.",
            "queue.py: OK - proper dead letter queue and retry with backoff.",
        ]
        for i, tid in enumerate(wf["task_ids"]):
            r = api.post(f"/api/tasks/{tid}/claim", json={"session_id": "codex"})
            assert r.status_code == 200
            r = api.post(f"/api/tasks/{tid}/complete", json={
                "result": review_results[i],
                "artifacts": [],
            })
            assert r.status_code == 200

        # Workflow should be complete
        r = api.get(f"/api/workflows/{wf['id']}/progress")
        progress = r.json()
        assert progress["completed_pct"] == 100.0
        assert progress["status"] == "done"

        # Get aggregated result
        r = api.get(f"/api/workflows/{wf['id']}/result")
        assert r.status_code == 200
        result = r.json()["result"]
        assert "CRITICAL" in result
        assert "hardcoded JWT" in result
        assert "dead letter queue" in result


# ─── Scenario 3: Pipeline design→implement→review ────────────────────────────

class TestPipelineWorkflow:
    """
    Real scenario: Design an API, implement it, then review.
    Validates that each step blocks until the previous completes.
    """

    def test_pipeline_sequential_execution(self, api, cleanup_tasks):
        r = api.post("/api/workflows", json={
            "template": "pipeline",
            "inputs": [],
            "creator": "tmos",
            "steps": [
                {"title": "Design user API", "spec": "Design REST API for user CRUD. Include endpoints, request/response schemas, error codes.", "assignee_type": "claude-code"},
                {"title": "Implement user API", "spec": "Implement the user API in FastAPI based on the design.", "assignee_type": "codex"},
                {"title": "Review user API", "spec": "Review the implementation for correctness, security, and performance.", "assignee_type": "claude-code"},
            ],
        })
        assert r.status_code == 200
        wf = r.json()
        t0, t1, t2 = wf["task_ids"]
        for tid in wf["task_ids"]:
            cleanup_tasks.append(tid)

        # Step 1 and 2 should NOT be claimable
        r = api.post(f"/api/tasks/{t1}/claim", json={"session_id": "w"})
        assert r.status_code == 409  # dependency unresolved
        r = api.post(f"/api/tasks/{t2}/claim", json={"session_id": "w"})
        assert r.status_code == 409

        # Step 0 IS claimable
        r = api.post(f"/api/tasks/{t0}/claim", json={"session_id": "designer"})
        assert r.status_code == 200

        # Complete step 0
        r = api.post(f"/api/tasks/{t0}/complete", json={
            "result": "API Design:\nPOST /users - create\nGET /users/{id} - read\nPUT /users/{id} - update\nDELETE /users/{id} - delete\nAll return JSON, 401 for unauth, 404 for not found.",
        })
        assert r.status_code == 200

        # Now step 1 should be claimable, step 2 still not
        r = api.post(f"/api/tasks/{t1}/claim", json={"session_id": "codex"})
        assert r.status_code == 200
        r = api.post(f"/api/tasks/{t2}/claim", json={"session_id": "reviewer"})
        assert r.status_code == 409

        # Complete step 1
        r = api.post(f"/api/tasks/{t1}/complete", json={
            "result": "Implemented 4 endpoints in users_router.py with Pydantic models and SQLAlchemy ORM.",
            "artifacts": ["src/api/users_router.py", "src/models/user.py"],
        })
        assert r.status_code == 200

        # Now step 2 is claimable
        r = api.post(f"/api/tasks/{t2}/claim", json={"session_id": "reviewer"})
        assert r.status_code == 200
        r = api.post(f"/api/tasks/{t2}/complete", json={
            "result": "LGTM. Minor: add index on email column for uniqueness check performance.",
        })
        assert r.status_code == 200

        # Workflow complete
        r = api.get(f"/api/workflows/{wf['id']}")
        assert r.json()["status"] == "done"


# ─── Scenario 4: Task failure and retry ──────────────────────────────────────

class TestFailureAndRetry:
    """
    Real scenario: A task fails (e.g., codex times out).
    The system releases it, another worker picks it up.
    """

    def test_fail_release_retry(self, api, cleanup_tasks):
        r = api.post("/api/tasks", json={
            "title": "Run expensive benchmark",
            "spec": "Run MLPerf inference benchmark on model X",
            "creator": "tmos",
            "assignee_type": "any",
        })
        task = r.json()
        cleanup_tasks.append(task["id"])

        # Worker 1 claims and fails
        api.post(f"/api/tasks/{task['id']}/claim", json={"session_id": "worker-1"})
        r = api.post(f"/api/tasks/{task['id']}/fail", json={"error": "OOM: GPU memory exhausted"})
        assert r.status_code == 200
        assert r.json()["status"] == "failed"

        # Cannot re-claim a failed task (need explicit re-queue)
        r = api.post(f"/api/tasks/{task['id']}/claim", json={"session_id": "worker-2"})
        assert r.status_code == 409

    def test_release_and_reclaim(self, api, cleanup_tasks):
        r = api.post("/api/tasks", json={
            "title": "Deploy service",
            "spec": "Deploy to staging",
            "creator": "tmos",
            "assignee_type": "any",
        })
        task = r.json()
        cleanup_tasks.append(task["id"])

        # Worker 1 claims but realizes it can't do it
        api.post(f"/api/tasks/{task['id']}/claim", json={"session_id": "worker-1"})
        api.post(f"/api/tasks/{task['id']}/release")

        # Worker 2 picks it up
        r = api.post(f"/api/tasks/{task['id']}/claim", json={"session_id": "worker-2"})
        assert r.status_code == 200
        assert r.json()["assignee"] == "worker-2"


# ─── Scenario 5: Pair review with disagreement ──────────────────────────────

class TestPairReviewScenario:
    """
    Real scenario: Two reviewers disagree.
    A reconciler must look at both and make a final call.
    """

    def test_disagreeing_reviewers(self, api, cleanup_tasks):
        r = api.post("/api/workflows", json={
            "template": "pair-review",
            "inputs": [{"diff": "Removed all error handling from payment processing"}],
            "creator": "tmos",
        })
        wf = r.json()
        t0, t1, t2 = wf["task_ids"]
        for tid in wf["task_ids"]:
            cleanup_tasks.append(tid)

        # Reviewer 1: approves
        api.post(f"/api/tasks/{t0}/claim", json={"session_id": "r1"})
        api.post(f"/api/tasks/{t0}/complete", json={
            "result": "APPROVE: Removing error handling simplifies the code. Errors are handled upstream.",
        })

        # Reviewer 2: rejects
        api.post(f"/api/tasks/{t1}/claim", json={"session_id": "r2"})
        api.post(f"/api/tasks/{t1}/complete", json={
            "result": "REJECT: Payment processing MUST have error handling. This will cause silent failures and money loss.",
        })

        # Reconciler now available
        r = api.post(f"/api/tasks/{t2}/claim", json={"session_id": "reconciler"})
        assert r.status_code == 200

        r = api.post(f"/api/tasks/{t2}/complete", json={
            "result": "VERDICT: REJECT. Reviewer 2 is correct — payment paths require explicit error handling. The 'upstream handling' claim is incorrect for this code path.",
        })
        assert r.status_code == 200

        # Workflow done with aggregated result
        r = api.get(f"/api/workflows/{wf['id']}/result")
        assert r.status_code == 200
        assert "REJECT" in r.json()["result"]


# ─── Scenario 6: Metrics evaluation ─────────────────────────────────────────

class TestMetricsEvaluation:
    """
    Verify that metrics are correctly tracked across multiple operations.
    """

    def test_metrics_capture_timing_and_success(self, api, cleanup_tasks):
        # Create and quickly complete a task
        r = api.post("/api/tasks", json={
            "title": "Quick task", "spec": "s", "creator": "bench", "assignee_type": "any"
        })
        t1 = r.json()
        cleanup_tasks.append(t1["id"])
        api.post(f"/api/tasks/{t1['id']}/claim", json={"session_id": "w"})
        api.post(f"/api/tasks/{t1['id']}/complete", json={"result": "done"})

        # Create and fail a task
        r = api.post("/api/tasks", json={
            "title": "Failing task", "spec": "s", "creator": "bench", "assignee_type": "any"
        })
        t2 = r.json()
        cleanup_tasks.append(t2["id"])
        api.post(f"/api/tasks/{t2['id']}/claim", json={"session_id": "w"})
        api.post(f"/api/tasks/{t2['id']}/fail", json={"error": "crash"})

        # Check stats
        r = api.get("/api/tasks/stats")
        stats = r.json()
        assert stats["total_tasks"] >= 2
        assert 0 < stats["success_rate"] <= 100
        assert stats["avg_duration_sec"] >= 0
