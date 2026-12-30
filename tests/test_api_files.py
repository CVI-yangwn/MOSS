import asyncio

from moss.api.files import _strip_file_line_suffix, share_file


def test_strip_editor_line_suffix_only_for_known_file_extensions():
    assert _strip_file_line_suffix("/tmp/report.md:12") == "/tmp/report.md"
    assert _strip_file_line_suffix("/tmp/report.md:12:8") == "/tmp/report.md"
    assert _strip_file_line_suffix("/tmp/report.md") == "/tmp/report.md"
    assert _strip_file_line_suffix("/tmp/report.data:12") == "/tmp/report.data:12"


def test_share_file_accepts_editor_style_absolute_path(tmp_path):
    path = tmp_path / "report.md"
    path.write_text("# report\n", encoding="utf-8")

    response = asyncio.run(share_file(path=f"{path}:1", raw="1"))

    assert response.status_code == 200
    assert response.path == str(path)
