"""Tests for the session -> SuiXinDa replay export."""

import json
import os
import shutil
import subprocess

import pytest

from moss.services import suixinda_export as sx


# --- redaction ---------------------------------------------------------------

def test_redacts_openai_style_keys():
    assert "sk-abcdefgh1234567890" not in sx.redact_secrets("key sk-abcdefgh1234567890 end")
    assert "[REDACTED]" in sx.redact_secrets("key sk-abcdefgh1234567890 end")


def test_redacts_labelled_secrets_but_keeps_the_label():
    out = sx.redact_secrets('api_key: "sk-shouldvanish12345"')
    assert "api_key" in out
    assert "sk-shouldvanish12345" not in out
    assert "[REDACTED]" in out


def test_redacts_bearer_jwt():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.SflKxwRJSMeKKF2QT4fw"
    assert jwt not in sx.redact_secrets("Authorization: Bearer " + jwt)


def test_leaves_normal_prose_and_paths_alone():
    text = "just a normal /root/path/file.py sentence with words"
    assert sx.redact_secrets(text) == text


# --- turn normalisation ------------------------------------------------------

def test_pi_string_assistant_becomes_a_text_step():
    msgs = [
        {"role": "user", "content": "hi", "timestamp": 1},
        {"role": "assistant", "content": "hello there", "timestamp": 2},
    ]
    turns = sx.normalize_turns(msgs)
    assert len(turns) == 1
    assert turns[0]["user"] == "hi"
    assert turns[0]["steps"] == [{"kind": "text", "text": "hello there"}]


def test_tool_use_pairs_with_its_result():
    msgs = [
        {"role": "user", "content": "run ls"},
        {"role": "assistant", "parts": [
            {"type": "text", "text": "sure"},
            {"type": "tool_use", "id": "t1", "name": "bash", "inputSummary": "ls -la"},
        ]},
        {"role": "tool_result", "toolUseId": "t1", "content": "a\nb"},
    ]
    turns = sx.normalize_turns(msgs)
    steps = turns[0]["steps"]
    tool = [s for s in steps if s["kind"] == "tool"][0]
    assert tool["name"] == "bash"
    assert tool["input"] == "ls -la"
    assert tool["result"] == "a\nb"


def test_orphan_tool_result_still_shows():
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "tool_result", "toolUseId": "gone", "content": "orphan output"},
    ]
    turns = sx.normalize_turns(msgs)
    tools = [s for s in turns[0]["steps"] if s["kind"] == "tool"]
    assert tools and tools[0]["result"] == "orphan output"


def test_secrets_are_redacted_inside_turns():
    msgs = [
        {"role": "user", "content": "here is sk-leak0123456789 for you"},
        {"role": "assistant", "content": "got sk-leak0123456789"},
    ]
    turns = sx.normalize_turns(msgs)
    blob = json.dumps(turns, ensure_ascii=False)
    assert "sk-leak0123456789" not in blob
    assert "[REDACTED]" in blob


def test_assistant_before_any_user_opens_a_turn():
    # resumed range that begins mid-conversation
    msgs = [{"role": "assistant", "content": "continuing"}]
    turns = sx.normalize_turns(msgs)
    assert len(turns) == 1
    assert turns[0]["steps"][0]["text"] == "continuing"


# --- component generation ----------------------------------------------------

def test_component_bakes_the_data_url_and_has_no_imports():
    js = sx.render_component("https://example.com/x.json")
    assert '"https://example.com/x.json"' in js
    assert "import " not in js
    assert js.startswith("export default function")


def test_component_is_valid_js():
    node = shutil.which("node") or "/tmp/dell-node-test/bin/node"
    if not os.path.exists(node) and not shutil.which("node"):
        pytest.skip("node not available")
    js = sx.render_component("https://example.com/x.json").replace("export default ", "return ", 1)
    src = "new Function('React','Ku','document','TextDecoder', " + json.dumps(js) + ")"
    proc = subprocess.run([node, "-e", f"try{{{src}; console.log('OK');}}catch(e){{console.error(e.message);process.exit(1);}}"],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


# --- orchestration -----------------------------------------------------------

def test_build_writes_local_js_and_data_and_never_uploads_the_js(tmp_path):
    uploaded = []

    def fake_upload(local_path, remote_name):
        uploaded.append((local_path, remote_name))
        return {"success": True, "url": f"https://storage.example.com/x/{remote_name}"}

    meta = {"title": "T", "harness": "pi", "cwd": "/tmp", "tmuxSession": "probe", "sessionId": "sid"}
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
    result = sx.build_suixinda_component(meta, msgs, {"start": 1, "end": 1},
                                         upload=fake_upload, output_dir=str(tmp_path))
    assert result["success"] is True
    assert os.path.exists(result["componentPath"])
    assert os.path.exists(result["dataLocalPath"])
    # exactly one upload, and it is the data json, not the .js
    assert len(uploaded) == 1
    assert uploaded[0][0].endswith(".data.json")
    assert result["dataUrl"] in open(result["componentPath"], encoding="utf-8").read()


def test_build_refuses_an_empty_range(tmp_path):
    result = sx.build_suixinda_component(
        {"title": "T"}, [], None,
        upload=lambda *a: {"success": True, "url": "x"}, output_dir=str(tmp_path))
    assert result["success"] is False


def test_build_surfaces_an_upload_failure(tmp_path):
    result = sx.build_suixinda_component(
        {"title": "T", "sessionId": "s"},
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}],
        None,
        upload=lambda *a: {"success": False, "error": "AccessDenied"},
        output_dir=str(tmp_path),
    )
    assert result["success"] is False
    assert "AccessDenied" in result["error"]
    # data was written locally even though the upload failed
    assert os.path.exists(result["dataLocalPath"])


# --- upload result parsing ---------------------------------------------------

def test_upload_treats_bcecmd_zero_exit_with_denied_as_failure(monkeypatch):
    class Proc:
        returncode = 0
        stdout = "progress\n[0] objects uploaded. [1] objects upload failed"
        stderr = "AccessDenied"

    monkeypatch.setattr(sx.subprocess, "run", lambda *a, **k: Proc())
    monkeypatch.setattr(sx.os.path, "isdir", lambda _p: False)
    result = sx.upload_data_json("/tmp/x.json", "x.json")
    assert result["success"] is False


def test_upload_accepts_the_positive_marker(monkeypatch):
    class Proc:
        returncode = 0
        stdout = "progress\n[1] objects uploaded. [0] objects upload failed"
        stderr = ""

    monkeypatch.setattr(sx.subprocess, "run", lambda *a, **k: Proc())
    monkeypatch.setattr(sx.os.path, "isdir", lambda _p: False)
    result = sx.upload_data_json("/tmp/x.json", "x.json")
    assert result["success"] is True
    assert result["url"].endswith("/x.json")


# --- turn selection (non-contiguous picker) ----------------------------------

from moss.services import agent_sessions as ag  # noqa: E402


def _sample_messages():
    return [
        {"role": "user", "content": "turn one"},
        {"role": "assistant", "content": "reply one"},
        {"role": "user", "content": "turn two"},
        {"role": "assistant", "content": "reply two"},
        {"role": "user", "content": "turn three"},
        {"role": "assistant", "content": "reply three"},
    ]


def test_filter_by_indices_keeps_only_selected_turns():
    msgs = _sample_messages()
    picked = ag._filter_messages_by_indices(msgs, {1, 3})
    users = [m["content"] for m in picked if m["role"] == "user"]
    assert users == ["turn one", "turn three"]
    # turn two's reply must be dropped
    assert not any(m["content"] == "reply two" for m in picked)


def test_filter_by_indices_empty_returns_all():
    msgs = _sample_messages()
    assert ag._filter_messages_by_indices(msgs, set()) == msgs


def test_clip_collapses_whitespace_and_truncates():
    assert sx._clip("  a   b  ") == "a b"
    out = sx._clip("x" * 300, 20)
    assert len(out) == 20 and out.endswith("\u2026")


def test_bcecmd_falls_back_to_moss_home_when_untracked(monkeypatch, tmp_path):
    from moss.services import session_history_store as shs

    fake_home = tmp_path / "moss_home"
    (fake_home / "bin").mkdir(parents=True)
    fake_bin = fake_home / "bin" / "bcecmd"
    fake_bin.write_text("#!/bin/sh\n")
    monkeypatch.delenv("BCECMD", raising=False)
    monkeypatch.setenv("MOSS_HOME", str(fake_home))
    monkeypatch.setattr(sx, "_REPO_DIR", str(tmp_path / "no_repo"))
    monkeypatch.setattr(shs, "REPO_BCECMD", tmp_path / "no_repo" / "bin" / "bcecmd")
    monkeypatch.setattr(shs, "BCECMD", "nonexistent_bcecmd_xyz")

    assert sx._bcecmd() == str(fake_bin)
    assert shs._bcecmd_path() == str(fake_bin)
