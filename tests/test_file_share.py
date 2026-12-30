import time
import urllib.request

from moss.services import file_share


def _open(url, headers=None):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers=headers or {})
    return opener.open(request, timeout=5)


def test_file_share_renders_downloads_ranges_and_revokes(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    monkeypatch.setenv("MOSS_FILE_SHARE_STATE_DIR", str(state_dir))
    monkeypatch.setenv("MOSS_FILE_SHARE_PORT_START", "8990")
    monkeypatch.setenv("MOSS_FILE_SHARE_PORT_END", "8999")
    monkeypatch.setenv("MOSS_FILE_SHARE_HOST", "127.0.0.1")

    markdown = tmp_path / "report with spaces.md"
    markdown.write_text("# Rendered report\n\nA verified share.\n")
    result = file_share.create_file_share(str(markdown), 3600)
    assert 8990 <= result["port"] <= 8999
    assert result["python"]
    assert "%20" in result["url"]
    assert b"marked.min.js" in _open(result["url"]).read()
    assert b"# Rendered report" in _open(result["downloadUrl"]).read()

    binary = tmp_path / "artifact.bin"
    binary.write_bytes(b"0123456789abcdef")
    binary_result = file_share.create_file_share(str(binary), 3600)
    token = binary_result["token"]
    range_url = f"http://127.0.0.1:{binary_result['port']}/f/{token}/artifact.bin"
    with _open(range_url, {"Range": "bytes=2-6"}) as response:
        assert response.status == 206
        assert response.read() == b"23456"

    assert file_share.revoke_file_share(result["token"])["success"]
    assert file_share.revoke_file_share(token)["success"]
    deadline = time.time() + 2
    while time.time() < deadline and file_share.list_file_shares()["running"]:
        time.sleep(0.05)
    assert not file_share.list_file_shares()["running"]
