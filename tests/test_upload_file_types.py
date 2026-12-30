"""Chat uploads accept every type the file picker offers; non-media downloads."""

import io
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import moss.api.files as files

HTML = (Path(__file__).resolve().parents[1] / "moss" / "static" / "index.html").read_text(encoding="utf-8")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(files, "_UPLOAD_DIR", str(tmp_path))
    app = FastAPI()
    app.include_router(files.router)
    return TestClient(app)


def test_every_picker_extension_is_accepted_by_the_server():
    accept = re.search(r'ref="fileInputRef" multiple accept="([^"]+)"', HTML).group(1)
    exts = {a for a in accept.split(",") if a.startswith(".")}
    assert exts and exts <= files._ALLOWED_UPLOAD_EXT


@pytest.mark.parametrize("name,kind", [("a.json", "document"), ("b.xlsx", "spreadsheet"), ("c.tgz", "archive")])
def test_non_media_upload_succeeds_with_its_kind(client, name, kind):
    r = client.post("/api/upload", files={"file": (name, io.BytesIO(b'{"k": 1}'))})
    assert r.status_code == 200 and r.json()["type"] == kind


def test_non_media_is_served_as_attachment_and_images_inline(client):
    doc = client.post("/api/upload", files={"file": ("x.xml", io.BytesIO(b"<html><script>1</script></html>"))}).json()
    r = client.get(f"/api/uploads/{doc['serveName']}")
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"].startswith("attachment")
    assert r.headers["x-content-type-options"] == "nosniff"
    img = client.post("/api/upload", files={"file": ("p.png", io.BytesIO(b"\x89PNG"))}).json()
    assert "attachment" not in client.get(f"/api/uploads/{img['serveName']}").headers.get("content-disposition", "")


def test_unknown_extension_still_rejected(client):
    assert client.post("/api/upload", files={"file": ("x.exe", io.BytesIO(b"MZ"))}).status_code == 400


def test_drag_overlay_only_for_file_drags():
    assert '@dragover.prevent="!orchOpen && handleDragOver($event)"' in HTML
    assert "includes('Files')" in HTML
    assert "finally { uploadingImage.value = false; }" in HTML


def test_large_history_image_is_served_by_url_not_dropped(tmp_path, monkeypatch):
    import base64
    import moss.api.agent as agent
    monkeypatch.setattr(files, "_UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr(agent, "_UI_HISTORY_IMAGE_LIMIT", 10)
    data = "data:image/png;base64," + base64.b64encode(b"\x89PNG" + b"x" * 200).decode()
    out = agent._compact_ui_history({"success": True, "messages": [{"role": "tool_result", "content": "", "images": [data]}]})
    img = out["messages"][0]["images"][0]
    assert img.startswith("/api/uploads/hist_") and img.endswith(".png")
    assert "imagesOmitted" not in out["messages"][0]
    assert (tmp_path / img.rsplit("/", 1)[1]).read_bytes().startswith(b"\x89PNG")


def test_spilled_images_expire_7_days_after_last_use(tmp_path, monkeypatch):
    import os, time
    import moss.api.agent as agent
    monkeypatch.setattr(files, "_UPLOAD_DIR", str(tmp_path))
    old, fresh, upload = tmp_path / "hist_old.png", tmp_path / "hist_new.png", tmp_path / "123_user.png"
    for f in (old, fresh, upload):
        f.write_bytes(b"x")
    eight_days = time.time() - 8 * 86400
    os.utime(old, (eight_days, eight_days)); os.utime(upload, (eight_days, eight_days))
    assert agent.prune_spilled_images() == 1
    assert not old.exists() and fresh.exists() and upload.exists()
