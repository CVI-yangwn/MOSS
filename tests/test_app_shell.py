"""App-shell HTTP behaviour: health probe and cacheable index."""

import os

# Startup handlers spawn loops that touch the real box (tmux discovery, the
# finish guard that can send "continue" into live panes). Disable before the app
# module is imported by the fixtures below.
os.environ.setdefault("MOSS_DISABLE_BACKGROUND_TASKS", "1")
os.environ.setdefault("MOSS_SIDECAR_SCHEDULER_ENABLED", "0")
os.environ.setdefault("MOSS_FINISH_GUARD_ENABLED", "0")

from fastapi.testclient import TestClient  # noqa: E402

from moss.app import app  # noqa: E402


def test_health_endpoint_reports_liveness():
    """Watchdogs need more than an open port; a wedged loop still LISTENs."""
    with TestClient(app) as client:
        resp = client.get("/health")

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["service"] == "moss"
    assert isinstance(body["pid"], int)
    assert body["uptimeSeconds"] >= 0


def test_index_revalidates_instead_of_resending_the_whole_shell():
    """index.html is ~600KB; no-store made every navigation re-download it."""
    with TestClient(app) as client:
        first = client.get("/")
        etag = first.headers["etag"]
        second = client.get("/", headers={"If-None-Match": etag})

    assert first.status_code == 200
    assert "no-store" not in first.headers["cache-control"]
    assert "no-cache" in first.headers["cache-control"]
    assert etag
    assert second.status_code == 304
    assert second.content == b""


def _route_paths(app) -> set[str]:
    """Every registered path, including routers pulled in by include_router.

    FastAPI <= 0.136 flattens an included router into ``app.routes``. 0.141 keeps
    a single ``_IncludedRouter`` wrapper per --include-- instead, so walking
    ``app.routes`` alone silently finds nothing.
    """
    paths: set[str] = set()
    stack = list(app.routes)
    while stack:
        route = stack.pop()
        path = getattr(route, "path", "")
        if path:
            paths.add(path)
        stack.extend(getattr(route, "routes", None) or [])
        inner = getattr(route, "original_router", None)
        if inner is not None:
            stack.extend(getattr(inner, "routes", None) or [])
    return paths


def test_rename_endpoint_exists_and_scopes_by_user():
    """PATCH .../name must exist: the UI called a route that was never written."""
    from fastapi.testclient import TestClient
    from moss.app import app

    assert "/api/agent/sessions/{session_id}/name" in _route_paths(app)

    with TestClient(app) as client:
        # Unknown session is a 404, not a silent success.
        resp = client.patch(
            "/api/agent/sessions/tmux%3Ano-such-session/name?harness=pi",
            json={"name": "x"},
        )
        assert resp.status_code == 404
        assert resp.json()["success"] is False
