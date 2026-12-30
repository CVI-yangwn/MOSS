"""A user prompt with a pasted image must still show up in the chat history."""

import json
from pathlib import Path

from moss.session_manager import _parse_history_tail, _parse_single_jsonl_entry, parse_jsonl_line

HTML = (Path(__file__).resolve().parents[1] / "moss" / "static" / "index.html").read_text(encoding="utf-8")


def _image_prompt_line():
    return json.dumps({
        "type": "user", "uuid": "u-1", "timestamp": "2026-11-02T08:00:00Z",
        "message": {"role": "user", "content": [
            {"type": "text", "text": "[Image #6]有时候会白屏"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "AAAA"}},
        ]},
    })


def test_both_parsers_keep_image_prompts_as_user_messages():
    for parse in (_parse_single_jsonl_entry, parse_jsonl_line):
        msg = parse(_image_prompt_line())
        assert msg == {
            "role": "user", "content": "[Image #6]有时候会白屏",
            "timestamp": "2026-11-02T08:00:00Z", "uuid": "u-1",
            "images": ["data:image/jpeg;base64,AAAA"],
        }


def test_meta_image_source_annotation_is_hidden():
    line = json.dumps({"type": "user", "isMeta": True, "timestamp": "t", "message": {"content": [
        {"type": "text", "text": "[Image: source: /tmp/moss_uploads/x.png]"}]}})
    assert _parse_single_jsonl_entry(line) is None
    assert parse_jsonl_line(line) is None


def test_tool_result_lists_are_unchanged():
    line = json.dumps({"type": "user", "timestamp": "t", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}})
    assert _parse_single_jsonl_entry(line) == [
        {"role": "tool_result", "content": "ok", "toolUseId": "x", "timestamp": "t"}]


def test_ui_renders_user_images_and_matches_upload_echo():
    assert 'class="msg-body user-message-images"' in HTML
    assert "function isSameLocalEcho(local, server)" in HTML
    assert "isSameLocalEcho(m, msg)" in HTML


def test_compact_summary_and_meta_string_entries_are_hidden_while_clear_preserved():
    compact_flagged = json.dumps({
        "type": "user", "uuid": "c-1", "timestamp": "2026-12-17T08:21:47Z",
        "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
        "message": {"role": "user", "content": "This session is being continued from a previous conversation that ran out of context."},
    })
    compact_legacy = json.dumps({
        "type": "user", "uuid": "c-2", "timestamp": "2026-12-17T08:24:08Z",
        "message": {"role": "user", "content": "This session is being continued from a previous conversation that ran out of context. Summary..."},
    })
    meta_str = json.dumps({
        "type": "user", "uuid": "m-1", "timestamp": "2026-12-17T08:00:00Z",
        "isMeta": True,
        "message": {"role": "user", "content": "<local-command-caveat>internal</local-command-caveat>"},
    })
    clear_cmd = json.dumps({
        "type": "user", "uuid": "clr-1", "timestamp": "2026-12-17T08:00:45Z",
        "message": {"role": "user", "content": "<command-name>/clear</command-name>"},
    })
    normal_user = json.dumps({
        "type": "user", "uuid": "u-real", "timestamp": "2026-12-17T08:02:00Z",
        "message": {"role": "user", "content": "帮我看看这个流程"},
    })
    for parse in (_parse_single_jsonl_entry, parse_jsonl_line):
        assert parse(compact_flagged) is None
        assert parse(compact_legacy) is None
        assert parse(meta_str) is None
        clr = parse(clear_cmd)
        assert clr is not None and clr["role"] == "user" and "/clear" in clr["content"]
        u = parse(normal_user)
        assert u is not None and u["role"] == "user" and u["content"] == "帮我看看这个流程"


def test_parse_history_tail_falls_back_when_oversized_eof_line_yields_zero_messages(tmp_path):
    """A >300KB attachment/tool_result line at EOF must not make _parse_history_tail return []."""
    jsonl = tmp_path / "sess.jsonl"
    lines = [
        json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-12-17T08:00:00Z", "message": {"role": "user", "content": "hello"}}),
        json.dumps({"type": "assistant", "uuid": "a1", "timestamp": "2026-12-17T08:00:05Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "world"}]}}),
        # 450KB attachment line exceeds need=50 * 6000 = 300KB chunk_size.
        json.dumps({"type": "attachment", "uuid": "att1", "timestamp": "2026-12-17T08:21:47Z", "payload": "X" * 450_000}),
    ]
    jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")

    msgs = _parse_history_tail(str(jsonl), 50)
    assert len(msgs) == 2
    assert msgs[0]["content"] == "hello"
    assert msgs[1]["parts"][0]["text"] == "world"
