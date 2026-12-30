"""Status line (model, effort, context usage) derived from Claude/Codex transcripts."""

import io
import json

import pytest

import moss.session_status as st

_REAL_PICKER_OPTIONS = st._picker_options


@pytest.fixture(autouse=True)
def _fresh_scans(monkeypatch):
    monkeypatch.setattr(st, "_scans", {})
    monkeypatch.setattr(st, "_process_env", lambda pid: {})
    monkeypatch.setattr(st, "_process_model_flag", lambda pid: "")
    monkeypatch.setattr(st, "_process_flag", lambda pid, name: "")
    monkeypatch.setattr(st, "_picker_options", lambda path: {})
    monkeypatch.setattr(st, "_claude_settings", lambda config_dir: ({}, ""))


def _write(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _append(path, records):
    with open(path, "a", encoding="utf-8") as f:
        f.write("".join(json.dumps(r) + "\n" for r in records))


def _assistant(ts, inp=0, cache_read=0, cache_create=0, model="claude-opus-5-5", effort="high", **extra):
    record = {"type": "assistant", "timestamp": ts, "message": {
        "model": model, "content": [],
        "usage": {"input_tokens": inp, "cache_read_input_tokens": cache_read,
                  "cache_creation_input_tokens": cache_create, "output_tokens": 9}}}
    if effort is not None:
        record["effort"] = effort
    record.update(extra)
    return record


def _model_cmd(text, ts="2026-10-19T08:00:00Z"):
    return {"type": "system", "subtype": "local_command", "timestamp": ts,
            "content": f"<local-command-stdout>{text}</local-command-stdout>"}


# ---------------------------------------------------------------- Claude Code

def test_claude_sums_usage_like_the_status_line(tmp_path):
    p = tmp_path / "s.jsonl"
    _write(p, [_model_cmd("Set model to `Opus 5.5[1m]` and saved as your default for new sessions"),
               _assistant("2026-10-19T14:15:31Z", inp=1000, cache_read=430000, cache_create=8054)])

    s = st.claude_status(str(p))

    assert s == {"model": "Opus 5.5[1m]", "apiModel": "claude-opus-5-5", "effort": "high",
                 "contextTokens": 439054, "contextWindow": 1_000_000, "contextPercent": 44,
                 "windowSource": "model-1m", "updatedAt": "2026-10-19T14:15:31Z"}


def test_claude_latest_model_command_wins(tmp_path):
    p = tmp_path / "s.jsonl"
    _write(p, [_model_cmd("Set model to `Opus 5.5[1m]`"), _model_cmd("Kept model as `Sonnet 5.5`"),
               _assistant("t", inp=150000)])

    s = st.claude_status(str(p))

    assert (s["model"], s["contextWindow"], s["contextPercent"], s["windowSource"]) == ("Sonnet 5.5", 200_000, 75, "default")


def test_claude_falls_back_to_process_model_env(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t", inp=300000)])
    monkeypatch.setattr(st, "_process_env", lambda pid: {"ANTHROPIC_MODEL": "claude-opus-5-5[1m]"} if pid == 7 else {})

    assert st.claude_status(str(p), pid=7)["contextWindow"] == 1_000_000
    assert st.claude_status(str(p), pid=0)["contextWindow"] == 200_000


def test_claude_falls_back_to_model_flag(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t", inp=10)])
    monkeypatch.setattr(st, "_process_model_flag", lambda pid: "opus[1m]")

    assert st.claude_status(str(p), pid=7)["model"] == "opus[1m]"


def test_claude_model_flag_beats_process_env(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t", inp=10)])
    monkeypatch.setattr(st, "_process_model_flag", lambda pid: "Sonnet 5.5")
    monkeypatch.setattr(st, "_process_env", lambda pid: {"ANTHROPIC_MODEL": "Opus 5.5[1m]"})

    assert st.claude_status(str(p), pid=7)["model"] == "Sonnet 5.5"


def test_claude_falls_back_to_settings_env_model(tmp_path, monkeypatch):
    # settings.json "env" is applied inside Claude, so it is not in /proc/<pid>/environ.
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t", inp=360000, model="claude-sonnet-5.5")])
    monkeypatch.setattr(st, "_claude_settings", lambda config_dir: ({"ANTHROPIC_MODEL": "Claude Sonnet 5.5[1m]"}, "fable"))

    s = st.claude_status(str(p), pid=7)

    assert (s["model"], s["contextWindow"], s["contextPercent"]) == ("Claude Sonnet 5.5[1m]", 1_000_000, 36)


def test_claude_settings_model_alias_resolves_through_default_env(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t", inp=10)])
    monkeypatch.setattr(st, "_claude_settings",
                        lambda config_dir: ({"ANTHROPIC_DEFAULT_FABLE_MODEL": "Opus 5.5[1m]"}, "fable"))

    assert st.claude_status(str(p), pid=7)["model"] == "Opus 5.5[1m]"


def test_claude_picker_label_resolves_to_1m_family_default(tmp_path, monkeypatch):
    # "/model" reports the label it picked ("Opus 5.5"); the [1m] lives in the
    # family default id from the --settings file MOSS launches with.
    p = tmp_path / "s.jsonl"
    _write(p, [_model_cmd("Set model to `Opus 5.5` and saved as your default"), _assistant("t", inp=200_000)])
    monkeypatch.setattr(st, "_process_flag", lambda pid, name: "/moss/launch.json" if name == "settings" else "")
    monkeypatch.setattr(st, "_claude_settings", lambda config_dir, path="": (
        ({"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5[1m]"}, "") if path == "/moss/launch.json" else ({}, "")))

    s = st.claude_status(str(p), pid=7)

    assert (s["model"], s["contextWindow"], s["contextPercent"], s["windowSource"]) == (
        "Opus 5.5", 1_000_000, 20, "model-1m")


def test_claude_picker_label_resolves_through_model_picker_options(tmp_path, monkeypatch):
    # The launcher's /model picker lists "Opus 4.8 · 1M" -> claude-opus-4-8[1m];
    # Claude logs the pick as plain "Opus 4.8".
    p = tmp_path / "s.jsonl"
    _write(p, [_model_cmd("Set model to `Opus 4.8` and saved as your default"), _assistant("t", inp=50_000)])
    monkeypatch.setattr(st, "_process_flag", lambda pid, name: "/moss/launch.json" if name == "settings" else "")
    monkeypatch.setattr(st, "_claude_settings", lambda config_dir, path="": (
        ({"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5[1m]"}, "") if path else ({}, "")))
    launch = tmp_path / "launch.json"
    launch.write_text(json.dumps({"modelPicker": {"options": [
        {"model": "claude-opus-4-8[1m]", "label": "Opus 4.8 · 1M"}]}}), encoding="utf-8")
    monkeypatch.setattr(st, "_picker_options", lambda path: _REAL_PICKER_OPTIONS(str(launch)))

    s = st.claude_status(str(p), pid=7)

    assert (s["model"], s["contextWindow"], s["windowSource"]) == ("Opus 4.8", 1_000_000, "model-1m")


def test_claude_launch_settings_env_outranks_process_env(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t", inp=10)])
    monkeypatch.setattr(st, "_process_flag", lambda pid, name: "/moss/launch.json" if name == "settings" else "")
    monkeypatch.setattr(st, "_claude_settings", lambda config_dir, path="": (
        ({"ANTHROPIC_MODEL": "claude-opus-4-8[1m]"}, "") if path else ({}, "")))
    monkeypatch.setattr(st, "_process_env", lambda pid: {"ANTHROPIC_MODEL": "claude-opus-4-8"})

    assert st.claude_status(str(p), pid=7)["contextWindow"] == 1_000_000


def test_claude_picker_label_with_other_version_keeps_200k(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_model_cmd("Set model to `Opus 5`"), _assistant("t", inp=10)])
    monkeypatch.setattr(st, "_claude_settings",
                        lambda config_dir, path="": ({"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5[1m]"}, ""))

    assert st.claude_status(str(p), pid=7)["contextWindow"] == 200_000


def test_claude_process_env_overrides_settings_env(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t", inp=10)])
    monkeypatch.setattr(st, "_claude_settings", lambda config_dir: ({"ANTHROPIC_MODEL": "Sonnet 5.5[1m]"}, ""))
    monkeypatch.setattr(st, "_process_env", lambda pid: {"ANTHROPIC_MODEL": "Sonnet 5.5"})

    assert st.claude_status(str(p), pid=7)["contextWindow"] == 200_000


def test_claude_default_window_and_api_model_without_any_hint(tmp_path):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t", inp=500000)])

    s = st.claude_status(str(p))

    assert (s["model"], s["contextWindow"], s["contextPercent"], s["windowSource"]) == ("claude-opus-5-5", 200_000, 100, "default")


def test_claude_disable_1m_env_keeps_200k(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_model_cmd("Set model to `Opus 5.5[1m]`"), _assistant("t", inp=100000)])
    monkeypatch.setattr(st, "_process_env", lambda pid: {"CLAUDE_CODE_DISABLE_1M_CONTEXT": "1"})

    assert st.claude_status(str(p), pid=7)["contextWindow"] == 200_000


def test_claude_disable_compact_max_tokens_wins(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_model_cmd("Set model to `Opus 5.5[1m]`"), _assistant("t", inp=100000)])
    monkeypatch.setattr(st, "_process_env", lambda pid: {"DISABLE_COMPACT": "1", "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "400000"})

    s = st.claude_status(str(p), pid=7)

    assert (s["contextWindow"], s["contextPercent"], s["windowSource"]) == (400_000, 25, "env-max")


def test_claude_ignores_sidechain_and_synthetic_records(tmp_path):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("main", inp=1000),
               _assistant("side", inp=9, isSidechain=True),
               _assistant("synthetic", inp=0, model="<synthetic>")])

    assert st.claude_status(str(p))["updatedAt"] == "main"


def test_claude_effort_absent_when_model_has_none(tmp_path):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t", inp=10, effort=None)])

    assert "effort" not in st.claude_status(str(p))


def test_claude_without_usage_has_no_status(tmp_path):
    p = tmp_path / "s.jsonl"
    _write(p, [{"type": "user", "message": {"content": "hi"}}, _model_cmd("Set model to `Opus 5.5[1m]`")])

    assert st.claude_status(str(p)) is None
    assert st.claude_status(None) is None
    assert st.claude_status(str(tmp_path / "missing.jsonl")) is None


def test_claude_model_command_far_from_the_end_is_kept(tmp_path):
    # /model is typed once; megabytes of later transcript must not lose it.
    p = tmp_path / "s.jsonl"
    filler = [{"type": "user", "message": {"content": "x" * 4000}} for _ in range(600)]
    _write(p, [_model_cmd("Set model to `Opus 5.5[1m]`")] + filler + [_assistant("t", inp=10)])

    assert st.claude_status(str(p))["contextWindow"] == 1_000_000


def test_claude_incremental_scan_reads_only_new_lines(tmp_path, monkeypatch):
    p = tmp_path / "s.jsonl"
    _write(p, [_model_cmd("Set model to `Opus 5.5[1m]`"), _assistant("t1", inp=100)])
    assert st.claude_status(str(p))["contextTokens"] == 100

    parsed = []
    real_fold = st._claude_fold
    monkeypatch.setattr(st, "_claude_fold", lambda facts, rec: (parsed.append(rec), real_fold(facts, rec)))
    _append(p, [_assistant("t2", inp=250)])

    s = st.claude_status(str(p))

    assert (s["contextTokens"], s["model"], s["updatedAt"]) == (250, "Opus 5.5[1m]", "t2")
    assert [r["timestamp"] for r in parsed] == ["t2"]


def test_claude_partial_trailing_line_is_read_once_complete(tmp_path):
    p = tmp_path / "s.jsonl"
    _write(p, [_assistant("t1", inp=100)])
    half = json.dumps(_assistant("t2", inp=200))
    with open(p, "a", encoding="utf-8") as f:
        f.write(half[:40])
    assert st.claude_status(str(p))["updatedAt"] == "t1"

    with open(p, "a", encoding="utf-8") as f:
        f.write(half[40:] + "\n")

    assert st.claude_status(str(p))["updatedAt"] == "t2"


def test_claude_rewritten_file_is_rescanned(tmp_path):
    p = tmp_path / "s.jsonl"
    _write(p, [_model_cmd("Set model to `Opus 5.5[1m]`"), _assistant("t1", inp=100)])
    st.claude_status(str(p))

    _write(p, [_assistant("t9", inp=5)])

    s = st.claude_status(str(p))
    assert (s["updatedAt"], s["contextWindow"]) == ("t9", 200_000)


# ---------------------------------------------------------------------- Codex

def _turn_context(model="gpt-6-astra", effort="high"):
    return {"type": "turn_context", "payload": {"cwd": "/w", "model": model, "effort": effort}}


def _token_count(ts, used, window=258400):
    return {"type": "event_msg", "timestamp": ts, "payload": {"type": "token_count", "info": {
        "total_token_usage": {"input_tokens": 9_999_999},
        "last_token_usage": {"input_tokens": used, "cached_input_tokens": used - 5000, "output_tokens": 572},
        "model_context_window": window}}}


def test_codex_reads_last_turn_context_and_token_count(tmp_path):
    p = tmp_path / "rollout.jsonl"
    _write(p, [{"type": "session_meta", "payload": {"id": "x"}},
               _turn_context("gpt-6-sol", "medium"), _token_count("a", 50000),
               _turn_context("gpt-6-astra", "high"), _token_count("b", 191989)])

    assert st.codex_status(str(p)) == {"model": "gpt-6-astra", "effort": "high", "contextTokens": 191989,
                                       "contextWindow": 258400, "contextPercent": 74,
                                       "windowSource": "codex", "updatedAt": "b"}


def test_codex_without_token_count_reports_model_only(tmp_path):
    p = tmp_path / "rollout.jsonl"
    _write(p, [_turn_context()])

    assert st.codex_status(str(p)) == {"model": "gpt-6-astra", "effort": "high"}


def test_codex_token_count_without_info_is_ignored(tmp_path):
    p = tmp_path / "rollout.jsonl"
    _write(p, [_turn_context(), {"type": "event_msg", "payload": {"type": "token_count", "info": None}}])

    assert "contextTokens" not in st.codex_status(str(p))


def test_codex_empty_rollout_has_no_status(tmp_path):
    p = tmp_path / "rollout.jsonl"
    _write(p, [{"type": "session_meta", "payload": {"id": "x"}}])

    assert st.codex_status(str(p)) is None


# ---------------------------------------------------------------- process env

_REAL_PROCESS_ENV = st._process_env
_REAL_CLAUDE_SETTINGS = st._claude_settings


def test_claude_settings_reads_only_whitelisted_env(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"model": "fable", "env": {
        "ANTHROPIC_MODEL": "Claude Sonnet 5.5[1m]", "ANTHROPIC_AUTH_TOKEN": "sk-secret", "HTTP_PROXY": "http://u:p@h"}}))

    assert _REAL_CLAUDE_SETTINGS(str(tmp_path)) == ({"ANTHROPIC_MODEL": "Claude Sonnet 5.5[1m]"}, "fable")
    assert _REAL_CLAUDE_SETTINGS(str(tmp_path / "missing")) == ({}, "")


def test_process_env_returns_only_whitelisted_keys(monkeypatch):
    environ = b"ANTHROPIC_MODEL=opus[1m]\0ANTHROPIC_AUTH_TOKEN=sk-secret\0DISABLE_COMPACT=1\0PATH=/bin\0"
    real_open = open
    monkeypatch.setattr("builtins.open", lambda path, *a, **k: io.BytesIO(environ)
                        if path == "/proc/7/environ" else real_open(path, *a, **k))

    assert _REAL_PROCESS_ENV(7) == {"ANTHROPIC_MODEL": "opus[1m]", "DISABLE_COMPACT": "1"}
    assert _REAL_PROCESS_ENV(0) == {}


# ------------------------------------------- Shared model window & AGY/Hermes/Pi

def test_infer_model_context_window_catalog():
    assert st.infer_model_context_window("gemini-4-neon-high") == (1_048_576, "model-inferred")
    assert st.infer_model_context_window("gemini-3.1-pro") == (524_288, "model-inferred")
    assert st.infer_model_context_window("openai/gpt-6-astra") == (1_050_000, "model-inferred")
    assert st.infer_model_context_window("claude-sonnet-5-5-medium") == (1_000_000, "model-inferred")
    assert st.infer_model_context_window("deepseek-v4.1-flash") == (1_000_000, "model-inferred")
    assert st.infer_model_context_window("custom-model[1m]") == (1_000_000, "model-1m")
    assert st.infer_model_context_window("completely-unknown-model") == (200_000, "default")


def test_agy_status_reads_planner_response_and_parses_effort(tmp_path):
    p = tmp_path / "transcript.jsonl"
    _write(p, [
        {"type": "USER_INPUT", "content": "hi"},
        {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
         "input_tokens": 2464, "cache_read_tokens": 206370, "output_tokens": 1428,
         "created_at": "2026-12-28T06:17:23Z"},
    ])

    s = st.agy_status(str(p))
    assert s == {
        "model": "gemini-4-neon",
        "apiModel": "gemini-4-neon-high",
        "effort": "high",
        "contextTokens": 208834,
        "contextWindow": 1_048_576,
        "contextPercent": 20,
        "windowSource": "model-inferred",
        "updatedAt": "2026-12-28T06:17:23Z",
    }

    # Incremental append updates usage and switched model
    _append(p, [
        {"type": "PLANNER_RESPONSE", "model": "claude-sonnet-5-5-medium",
         "input_tokens": 1500, "cache_read_tokens": 428500, "output_tokens": 50,
         "created_at": "2026-12-28T06:20:00Z"},
    ])
    s2 = st.agy_status(str(p))
    assert s2["model"] == "claude-sonnet-5-5"
    assert s2["effort"] == "medium"
    assert s2["contextTokens"] == 430000
    assert s2["contextWindow"] == 1_000_000
    assert s2["contextPercent"] == 43


def test_agy_session_falls_back_to_transcript_status_when_native_pane_lacks_statusline(tmp_path):
    from moss.agent_bridge.agy import _session

    transcript = tmp_path / "transcript.jsonl"
    _write(transcript, [
        {"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
         "input_tokens": 3000, "cache_read_tokens": 311572, "output_tokens": 200,
         "created_at": "2026-12-28T06:17:23Z"},
    ])
    sid = "6af8965a-f216-41ff-b83f-046e31bf3e15"
    # Native AGY session without statusLine callback has empty model & context_window
    native = _session({
        "conversation_id": sid,
        "transcript_path": str(transcript),
        "cwd": str(tmp_path),
        "agent_state": "idle",
        "updatedAt": "2026-12-28T06:17:00Z",
    })
    assert native is not None
    sl = native.raw["statusLine"]
    assert sl["model"] == "gemini-4-neon"
    assert sl["effort"] == "high"
    assert sl["contextTokens"] == 314572
    assert sl["contextWindow"] == 1_048_576
    assert sl["contextPercent"] == 30
    assert native.raw["model"] == "gemini-4-neon"

    # Instrumented AGY session keeps its exact statusLine payload untouched
    instrumented = _session({
        "conversation_id": sid,
        "transcript_path": str(transcript),
        "cwd": str(tmp_path),
        "model": {"id": "gemini-4-neon-high", "display_name": "Gemini Neon (High)", "effort": "high"},
        "context_window": {
            "context_window_size": 1_048_576,
            "used_percentage": 12.5,
            "current_usage": {"input_tokens": 131072, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
        },
        "agent_state": "idle",
        "updatedAt": "2026-12-28T06:18:00Z",
    })
    assert instrumented.raw["statusLine"]["contextWindow"] == 1_048_576
    assert instrumented.raw["statusLine"]["contextPercent"] == 12.5
    assert instrumented.raw["statusLine"]["contextTokens"] == 131072
    assert instrumented.raw["statusLine"]["windowSource"] == "agy"


def test_hermes_session_uses_usage_anchor_instead_of_cumulative_totals(tmp_path):
    from moss.agent_bridge.hermes import _build_session

    db_path = tmp_path / "state.db"
    db_path.write_text("", encoding="utf-8")
    # Multi-turn session: cumulative input+cache is 239M, real current context in _usage_anchor is 312k
    sess = _build_session(
        sid="local-e8260383c22b",
        db_row={
            "model": "gpt-6-astra",
            "cwd": str(tmp_path),
            "input_tokens": 10_386_366,
            "cache_read_tokens": 228_926_502,
            "output_tokens": 1_480_657,
            "api_call_count": 844,
            "model_config": json.dumps({"_usage_anchor": {"prompt_tokens": 312_328, "completion_tokens": 152}}),
            "last_activity_at": 1798000000.0,
        },
        db_path=db_path,
        hermes_home=tmp_path,
    )
    sl = sess.raw["statusLine"]
    assert sl["model"] == "gpt-6-astra"
    assert sl["contextTokens"] == 312_328
    assert sl["contextWindow"] == 1_050_000
    assert sl["contextPercent"] == 30
    assert sl["windowSource"] == "model-inferred"

    # Multi-turn session without _usage_anchor must NOT report bogus 239M cumulative total as context
    no_anchor = _build_session(
        sid="local-legacy",
        db_row={
            "model": "gpt-6-astra",
            "cwd": str(tmp_path),
            "input_tokens": 5_000_000,
            "cache_read_tokens": 50_000_000,
            "api_call_count": 50,
            "model_config": "{}",
            "last_activity_at": 1798000000.0,
        },
        db_path=db_path,
        hermes_home=tmp_path,
    )
    assert "contextWindow" not in no_anchor.raw["statusLine"]
    assert no_anchor.raw["statusLine"]["contextTokens"] == 0


def test_claude_last_user_message_survives_large_tool_outputs_and_list_content(tmp_path):
    p = tmp_path / "claude.jsonl"
    # User prompt buried behind >64KB of tool_result/assistant noise + synthetic compact/meta rows
    _write(p, [
        {"type": "user", "message": {"role": "user", "content": "请把图片重新画一遍"}},
        {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x" * 70_000}]}},
        {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": "This session is being continued from a previous conversation"}},
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": "<local-command-caveat>ignore</local-command-caveat>"}},
        {"type": "user", "message": {"role": "user", "content": "<task-notification>bg done</task-notification>"}},
    ])
    assert st.claude_last_user_message(str(p)) == "请把图片重新画一遍"

    # Appending a multimodal list-content user message updates incrementally
    _append(p, [
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "data": "abc"}},
            {"type": "text", "text": "看这张截图帮我统一左栏"},
        ]}},
    ])
    assert st.claude_last_user_message(str(p)) == "看这张截图帮我统一左栏"
