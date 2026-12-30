"""Tests for the session canvas API (/api/canvas, /api/canvas/sync)."""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from moss.api import canvas as canvas_api


def _make_client(tmp_path, monkeypatch):
    monkeypatch.setattr(canvas_api, "PERSIST_DIR", str(tmp_path))
    monkeypatch.setattr(canvas_api, "CANVAS_FILE", str(tmp_path / "canvas.json"))
    app = FastAPI()
    app.include_router(canvas_api.router)
    return TestClient(app)


def test_canvas_get_returns_empty_when_never_saved(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    resp = client.get("/api/canvas")
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["canvas"] == {}


def test_canvas_put_then_get_roundtrip(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    payload = {
        "name": "My Board",
        "nodes": [
            {"id": "s1", "globalSessionId": "g1", "title": "worker", "x": 10, "y": 20},
            {"id": "s2", "globalSessionId": "g2", "title": "reviewer", "x": 30, "y": 40},
        ],
        "edges": [{"source": "g1", "target": "g2"}],
        "viewport": {"x": 1, "y": 2, "zoom": 1.5},
    }
    resp = client.put("/api/canvas", json=payload)
    assert resp.status_code == 200
    assert resp.json()["success"] is True

    saved = client.get("/api/canvas").json()["canvas"]
    assert saved["name"] == "My Board"
    assert {n["globalSessionId"] for n in saved["nodes"]} == {"g1", "g2"}
    assert saved["viewport"]["zoom"] == 1.5
    assert saved["edges"] == [{"source": "g1", "target": "g2"}]
    assert saved["updatedAt"] > 0


def test_canvas_put_rejects_bad_shapes(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    assert client.put("/api/canvas", json={"nodes": "nope"}).status_code == 400
    assert client.put("/api/canvas", json={"viewport": {"x": "a"}}).status_code == 400


def test_canvas_put_rejects_non_object(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    resp = client.put("/api/canvas", content=b"[1,2]", headers={"Content-Type": "application/json"})
    assert resp.status_code == 400


def test_canvas_sync_rebuilds_nodes_and_keeps_positions(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    client.put(
        "/api/canvas",
        json={
            "nodes": [
                {"globalSessionId": "g1", "title": "old title", "x": 10, "y": 20},
                {"globalSessionId": "gone", "title": "dead session", "x": 99, "y": 99},
            ],
            "edges": [
                {"source": "g1", "target": "gone"},
                {"source": "g1", "target": "g2"},
            ],
            "viewport": {"x": 5, "y": 5, "zoom": 1},
        },
    )
    live = [
        {"globalSessionId": "g1", "title": "fresh title", "harness": "pi"},
        {"globalSessionId": "g2", "title": "newcomer", "harness": "claude"},
    ]
    monkeypatch.setattr(canvas_api, "_discover_sessions", lambda: live)

    resp = client.post("/api/canvas/sync")
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["sessionCount"] == 2

    nodes = {n["globalSessionId"]: n for n in data["canvas"]["nodes"]}
    # Live fields come from discovery, layout survives from the save.
    assert nodes["g1"]["title"] == "fresh title"
    assert nodes["g1"]["x"] == 10 and nodes["g1"]["y"] == 20
    assert "gone" not in nodes
    assert nodes["g2"]["title"] == "newcomer"
    # Edges to dead nodes are dropped, edges between live nodes survive.
    assert data["canvas"]["edges"] == [{"source": "g1", "target": "g2"}]
    # The synced canvas is persisted: a plain GET returns the same nodes.
    again = client.get("/api/canvas").json()["canvas"]
    assert {n["globalSessionId"] for n in again["nodes"]} == {"g1", "g2"}


def test_canvas_sync_degrades_when_discovery_fails(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    client.put(
        "/api/canvas",
        json={"nodes": [{"globalSessionId": "g1", "x": 1, "y": 2}], "edges": []},
    )

    def boom():
        raise RuntimeError("discovery exploded")

    monkeypatch.setattr(canvas_api, "_discover_sessions", boom)
    resp = client.post("/api/canvas/sync")
    assert resp.status_code == 200
    assert resp.json()["canvas"]["nodes"] == []


def test_canvas_write_is_atomic_json(tmp_path, monkeypatch):
    client = _make_client(tmp_path, monkeypatch)
    client.put("/api/canvas", json={"nodes": [{"globalSessionId": "g1"}], "edges": []})
    raw = (tmp_path / "canvas.json").read_text(encoding="utf-8")
    assert json.loads(raw)["nodes"][0]["globalSessionId"] == "g1"
    # No temp files left behind.
    assert [p.name for p in tmp_path.iterdir()] == ["canvas.json"]
