import json
import os
from types import SimpleNamespace

from starlette.requests import Request

from moss import agent_secrets
from moss.api import agent as agent_api
from moss.api import sessions as sessions_api
from moss.api import settings as settings_api


async def _async_value(value):
    return value


def _request(username: str = "alice", user_id: str = "user:alice") -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [
            (b"x-moss-username", username.encode()),
            (b"x-moss-user-id", user_id.encode()),
        ],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def _json_request(body: dict, username: str = "alice", user_id: str = "user:alice") -> Request:
    payload = json.dumps(body).encode()
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/",
        "headers": [
            (b"x-moss-username", username.encode()),
            (b"x-moss-user-id", user_id.encode()),
            (b"content-type", b"application/json"),
        ],
        "server": ("testserver", 80),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    return Request(scope, receive)


def test_agent_send_is_idempotent_for_duplicate_mobile_posts(monkeypatch):
    import asyncio

    calls = []
    from moss.services import send_dedupe
    monkeypatch.setattr(send_dedupe, "_ENTRIES", {})
    monkeypatch.setattr(send_dedupe, "_TTL_SECONDS", 60)
    monkeypatch.setattr(agent_api, "get_agent_session", lambda sid, harness="": {
        "sessionId": sid,
        "harness": harness or "pi",
        "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_api, "can_write_session", lambda meta, user: True)

    def fake_send(sid, message, harness=None):
        calls.append((sid, message, harness))
        return {"success": True, "method": "tmux-send-keys"}

    monkeypatch.setattr(agent_api, "send_agent_message", fake_send)
    body = {"message": "hello from mobile", "clientMessageId": "same-tap"}

    first = asyncio.run(agent_api.send("tmux:pi-demo", _json_request(body), "pi"))
    second_body = {"message": "hello from mobile", "clientMessageId": "second-tap"}
    second = asyncio.run(agent_api.send("tmux:pi-demo", _json_request(second_body), "pi"))

    assert first.status_code == 200
    assert second.status_code == 200
    assert json.loads(second.body)["deduped"] is True
    assert calls == [("tmux:pi-demo", "hello from mobile", "pi")]


def test_codex_resume_preflight_materializes_legacy_history(monkeypatch, tmp_path):
    import asyncio

    from moss import session_manager

    sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    source = tmp_path / "global" / "sessions" / "2026" / "08" / "12" / f"rollout-{sid}.jsonl"
    source.parent.mkdir(parents=True)
    source.write_text('{"type":"session_meta"}\n')
    owner_home = tmp_path / "owner-codex"
    monkeypatch.setattr(session_manager, "owner_harness_home", lambda _owner, _harness: str(owner_home))
    monkeypatch.setattr(sessions_api, "tmux_queue_clear", lambda _sid: None)
    monkeypatch.setattr(sessions_api, "kill_tmux_session", lambda _name: {"success": True})
    monkeypatch.setattr(sessions_api.asyncio, "sleep", lambda _seconds: _async_value(None))
    monkeypatch.setattr(
        sessions_api,
        "_start_resumed_tmux_unlocked",
        lambda *_args: _async_value({"success": True, "resumeSessionId": sid}),
    )

    result = asyncio.run(sessions_api._recreate_resumed_tmux_unlocked(
        sid,
        {"sessionId": sid, "jsonlPath": str(source), "ownerUserId": "user:alice"},
        sessions_api.CurrentUser("user:alice", "alice", True),
        "rio-history",
        "codex",
    ))

    target = owner_home / "sessions" / "2026" / "08" / "12" / source.name
    assert result["success"] is True
    assert target.exists()
    assert not target.is_symlink()
    assert target.read_text(encoding="utf-8") == source.read_text(encoding="utf-8")


def test_codex_resume_preflight_failure_preserves_running_tmux(monkeypatch, tmp_path):
    import asyncio

    killed = []
    sid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    monkeypatch.setattr(sessions_api, "kill_tmux_session", lambda name: killed.append(name) or {"success": True})

    result = asyncio.run(sessions_api._recreate_resumed_tmux_unlocked(
        sid,
        {"sessionId": sid, "jsonlPath": str(tmp_path / "missing.jsonl"), "ownerUserId": "user:alice"},
        sessions_api.CurrentUser("user:alice", "alice", True),
        "rio-preserved",
        "codex",
    ))

    assert result["failedStage"] == "resume-preflight"
    assert result["preservedTmux"] == "rio-preserved"
    assert killed == []


def test_resume_recreation_preserves_fork_parent_lineage(monkeypatch, tmp_path):
    import asyncio

    sid = "99999999-9999-9999-9999-999999999999"
    parent_sid = "aaaaaaaa-1111-2222-3333-bbbbbbbbbbbb"
    create_calls = []

    def fake_create(*args, **kwargs):
        create_calls.append((args, kwargs))
        return {"success": True, "name": args[0]}

    monkeypatch.setattr(sessions_api, "create_tmux_session", fake_create)
    monkeypatch.setattr(sessions_api, "set_tmux_owner", lambda *_args: None)
    monkeypatch.setattr(sessions_api, "clear_agent_session_cache", lambda: None)
    monkeypatch.setattr(sessions_api, "_wait_for_session_reconnect", lambda *_args, **_kwargs: _async_value(True))

    result = asyncio.run(sessions_api._start_resumed_tmux_unlocked(
        sid,
        {
            "sessionId": sid,
            "cwd": str(tmp_path),
            "ownerUserId": "user:alice",
            "ownerUsername": "alice",
            "forkParentSessionId": parent_sid,
        },
        sessions_api.CurrentUser("user:alice", "alice", True),
        "fork-resume",
        "codex",
    ))

    assert result["success"] is True
    assert create_calls[0][1]["fork_parent_session_id"] == parent_sid


def test_resume_recreation_keeps_live_unmapped_tmux(monkeypatch, tmp_path):
    import asyncio

    sid = "12121212-1212-1212-1212-121212121212"
    calls = []

    def fake_create(name, cwd, resume_session_id, dangerous, agent_type, owner_user_id, owner_username):
        calls.append(("create", name, cwd, resume_session_id, dangerous, agent_type, owner_user_id, owner_username))
        return {"success": True, "name": name}

    monkeypatch.setattr(sessions_api, "create_tmux_session", fake_create)
    monkeypatch.setattr(sessions_api, "set_tmux_owner", lambda *_args: None)
    monkeypatch.setattr(sessions_api, "clear_agent_session_cache", lambda: None)
    monkeypatch.setattr(sessions_api, "_wait_for_session_reconnect", lambda *_args, **_kwargs: _async_value(False))
    monkeypatch.setattr(sessions_api, "tmux_has_live_agent_process", lambda *_args: True)
    monkeypatch.setattr(sessions_api, "kill_tmux_session", lambda name: calls.append(("kill", name)) or {"success": True})

    result = asyncio.run(sessions_api._start_resumed_tmux_unlocked(
        sid,
        {"sessionId": sid, "cwd": str(tmp_path), "ownerUserId": "user:alice", "ownerUsername": "alice"},
        sessions_api.CurrentUser("user:alice", "alice", True),
        "live-unmapped",
        "codex",
    ))

    assert result["success"] is True
    assert result["reconnectPending"] is True
    assert result["sessionPreserved"] is True
    assert not any(call[0] == "kill" for call in calls)


def test_reload_rollback_failure_creates_rescue_tmux(monkeypatch, tmp_path):
    import asyncio

    sid = "34343434-3434-3434-3434-343434343434"
    calls = []
    monkeypatch.setattr(sessions_api.subprocess, "run", lambda *args, **kwargs:
                        SimpleNamespace(returncode=0, stdout="@single\n"))

    async def failed_restart(*_args):
        return {"success": False, "error": "resume failed", "failedStage": "resume-create"}

    async def failed_rollback(*_args):
        return {"success": False, "error": "rollback failed", "failedStage": "rollback-resume"}

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(sessions_api.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(sessions_api, "_write_session_rescue_snapshot", lambda *_args: str(tmp_path / "rescue.md"))
    monkeypatch.setattr(sessions_api, "_recreate_resumed_tmux_unlocked", failed_restart)
    monkeypatch.setattr(sessions_api, "_start_resumed_tmux_unlocked", failed_rollback)
    monkeypatch.setattr(sessions_api, "kill_tmux_session", lambda name: calls.append(("kill", name)) or {"success": True})
    monkeypatch.setattr(sessions_api, "_start_rescue_tmux", lambda *args: calls.append(("rescue", args[2])) or {"success": True, "tmux": args[2]})

    result = asyncio.run(sessions_api._recreate_resumed_tmux(
        sid,
        {"sessionId": sid, "cwd": str(tmp_path), "ownerUserId": "user:alice", "ownerUsername": "alice"},
        sessions_api.CurrentUser("user:alice", "alice", True),
        "rollback-rescue",
        "codex",
    ))

    assert result["rolledBack"] is False
    assert result["sessionPreserved"] is True
    assert result["rescueTmux"]["success"] is True
    assert ("rescue", "rollback-rescue") in calls


def test_codex_reload_rejects_shared_tmux_window(monkeypatch):
    import asyncio

    monkeypatch.setattr(sessions_api, "kill_tmux_session",
                        lambda *_: (_ for _ in ()).throw(AssertionError("must not stop shared session")))
    result = asyncio.run(sessions_api._recreate_resumed_tmux(
        "12345678-1234-1234-1234-123456789abc", {},
        sessions_api.CurrentUser("user:alice", "alice", True), "society_2:7", "codex"))
    assert result["success"] is False
    assert result["sessionPreserved"] is True


def test_model_switch_restarts_and_resumes_same_session(monkeypatch, tmp_path):
    import asyncio

    sid = "33333333-3333-3333-3333-333333333333"
    stored = {"base_url": "https://old.example/v1", "api_key": "old-key", "model": "old-model", "provider": "ebill"}
    calls = []

    async def target(_sid, _harness):
        return ({
            "sessionId": sid, "cwd": str(tmp_path), "ownerUserId": "user:alice", "ownerUsername": "alice", "kind": "codex",
        }, "codex-switch-test")

    async def recreate(*args):
        calls.append(("recreate", args))
        return {"success": True, "sessionId": sid, "resumeSessionId": sid, "tmux": "codex-switch-test", "agentType": "codex"}

    monkeypatch.setattr(sessions_api, "_resumable_target", target)
    monkeypatch.setattr(sessions_api, "can_write_session", lambda meta, user: True)
    monkeypatch.setattr(sessions_api, "get_owner_config", lambda owner, harness: dict(stored))
    monkeypatch.setattr(sessions_api, "probe_harness_models", lambda *args: {
        "success": True,
        "verifiedModel": "gpt-new",
    })
    monkeypatch.setattr(sessions_api, "set_owner_config", lambda owner, harness, values: calls.append(("config", owner, harness, dict(values))) or stored.update(values))
    monkeypatch.setattr(sessions_api, "launch_env", lambda owner, harness, cwd: calls.append(("env", owner, harness, cwd)) or {})
    monkeypatch.setattr(sessions_api, "_recreate_resumed_tmux_unlocked", recreate)

    response = asyncio.run(sessions_api.switch_session_model(
        sid,
        _json_request({
            "harness": "codex",
            "base_url": "https://new.example/v1",
            "api_key": "new-secret",
            "model": "gpt-new",
            "provider": "ebill-new",
        }),
    ))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload["success"] is True
    assert payload["resumeSessionId"] == sid
    assert payload["model"] == "gpt-new"
    assert payload["appliedConfig"]["has_api_key"] is True
    assert "new-secret" not in json.dumps(payload)
    assert stored["model"] == "gpt-new"
    assert calls[-1][0] == "recreate"


def test_model_switch_allows_transient_preflight_for_listed_model(monkeypatch, tmp_path):
    import asyncio

    sid = "34343434-3434-3434-3434-343434343434"
    stored = {"base_url": "https://old.example/v1", "api_key": "old-key", "model": "old-model", "provider": "ebill"}
    calls = []

    async def target(_sid, _harness):
        return ({
            "sessionId": sid,
            "cwd": str(tmp_path),
            "ownerUserId": "user:alice",
            "ownerUsername": "alice",
            "kind": "codex",
        }, "codex-switch-test")

    async def recreate(*args):
        calls.append(("recreate", args))
        return {"success": True, "sessionId": sid, "resumeSessionId": sid, "tmux": "codex-switch-test", "agentType": "codex"}

    monkeypatch.setattr(sessions_api, "_resumable_target", target)
    monkeypatch.setattr(sessions_api, "can_write_session", lambda meta, user: True)
    monkeypatch.setattr(sessions_api, "get_owner_config", lambda owner, harness: dict(stored))
    monkeypatch.setattr(sessions_api, "probe_harness_models", lambda *args: {
        "success": True,
        "verifiedModel": "",
        "modelListed": True,
        "preflightTransient": True,
        "statusCode": 503,
        "warning": "Model preflight was inconclusive (HTTP 503); the model is listed by /models.",
    })
    monkeypatch.setattr(sessions_api, "set_owner_config", lambda owner, harness, values: calls.append(("config", owner, harness, dict(values))) or stored.update(values))
    monkeypatch.setattr(sessions_api, "launch_env", lambda owner, harness, cwd: calls.append(("env", owner, harness, cwd)) or {})
    monkeypatch.setattr(sessions_api, "_recreate_resumed_tmux_unlocked", recreate)

    response = asyncio.run(sessions_api.switch_session_model(
        sid,
        _json_request({
            "harness": "codex",
            "base_url": "https://new.example/v1",
            "api_key": "new-secret",
            "model": "gpt-new",
            "provider": "ebill",
        }),
    ))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload["success"] is True
    assert payload["preflightTransient"] is True
    assert payload["preflightStatusCode"] == 503
    assert payload["model"] == "gpt-new"
    assert stored["model"] == "gpt-new"
    assert calls[-1][0] == "recreate"


def test_model_switch_rolls_back_config_when_resume_fails(monkeypatch, tmp_path):
    import asyncio

    sid = "44444444-4444-4444-4444-444444444444"
    old = {"base_url": "https://old.example/v1", "api_key": "old-key", "model": "old-model", "provider": "ebill"}
    stored = dict(old)

    async def target(_sid, _harness):
        return ({"sessionId": sid, "cwd": str(tmp_path), "ownerUserId": "user:alice", "kind": "codex"}, "codex-switch-test")

    async def recreate(*_args):
        return {"success": False, "error": "resume failed"}

    monkeypatch.setattr(sessions_api, "_resumable_target", target)
    monkeypatch.setattr(sessions_api, "can_write_session", lambda meta, user: True)
    monkeypatch.setattr(sessions_api, "get_owner_config", lambda owner, harness: dict(old))
    monkeypatch.setattr(sessions_api, "probe_harness_models", lambda *args: {
        "success": True,
        "verifiedModel": "gpt-bad",
    })
    monkeypatch.setattr(sessions_api, "set_owner_config", lambda owner, harness, values: stored.update(values))
    monkeypatch.setattr(sessions_api, "launch_env", lambda owner, harness, cwd: {})
    monkeypatch.setattr(sessions_api, "_recreate_resumed_tmux_unlocked", recreate)
    monkeypatch.setattr(sessions_api, "kill_tmux_session", lambda _name: {"success": True})
    monkeypatch.setattr(sessions_api, "_start_resumed_tmux_unlocked", lambda *args: _async_value({"success": True, "tmux": "codex-switch-test"}))

    response = asyncio.run(sessions_api.switch_session_model(
        sid,
        _json_request({"harness": "codex", "model": "gpt-bad", "api_key": "bad-key"}),
    ))
    payload = json.loads(response.body)

    assert response.status_code == 500
    assert payload["rolledBack"] is True
    assert stored == old
    assert payload["rollbackResume"]["success"] is True


def test_hot_model_switch_sends_model_command_without_recreating_tmux(monkeypatch, tmp_path):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    calls = []
    stored = {"base_url": "https://old.example/v1", "api_key": "old-key", "model": "old-model", "provider": "ebill"}
    sid = "55555555-5555-5555-5555-555555555555"
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda _sid, harness=None: {
        "sessionId": sid,
        "harness": "codex",
        "tmuxSession": "codex-hot-test",
        "cwd": str(tmp_path),
        "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda meta, user: False)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda meta, user: True)
    monkeypatch.setattr(agent_sessions, "get_owner_config", lambda owner, harness: dict(stored))
    monkeypatch.setattr(agent_sessions, "set_owner_config", lambda owner, harness, values: (calls.append(("config", dict(values))), stored.update(values)))
    monkeypatch.setattr(agent_sessions, "launch_env", lambda owner, harness, cwd: {"CODEX_MODEL": stored["model"]})
    monkeypatch.setattr(agent_sessions, "clear_agent_session_cache", lambda: calls.append(("clear",)))
    monkeypatch.setattr(agent_sessions.subprocess, "run", lambda *args, **kwargs: calls.append(("tmux", args[0])) or SimpleNamespace(returncode=0))
    monkeypatch.setattr("moss.session_manager.send_tmux_prompt", lambda tmux, text: calls.append(("send", tmux, text)) or {"success": True, "method": "tmux"})

    result = agent_sessions.hot_switch_agent_model(
        sid, CurrentUser("user:alice", "alice"), "codex", "gpt-new", "ebill"
    )

    assert result["success"] is True
    assert result["model"] == "gpt-new"
    assert stored["model"] == "gpt-new"
    assert ("send", "codex-hot-test", "/model gpt-new") in calls
    assert not any(call[0] == "recreate" for call in calls)


def test_codex_hot_switch_rejects_provider_change_without_mutating_config(monkeypatch, tmp_path):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    calls = []
    stored = {"base_url": "https://old.example/v1", "api_key": "old-key", "model": "old-model", "provider": "ebill"}
    sid = "abababab-abab-abab-abab-abababababab"
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda _sid, harness=None: {
        "sessionId": sid,
        "harness": "codex",
        "tmuxSession": "codex-provider-test",
        "cwd": str(tmp_path),
        "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda _meta, _user: False)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda _meta, _user: True)
    monkeypatch.setattr(agent_sessions, "get_owner_config", lambda _owner, _harness: dict(stored))
    monkeypatch.setattr(
        agent_sessions,
        "set_owner_config",
        lambda _owner, _harness, values: calls.append(("config", dict(values))) or stored.update(values),
    )

    result = agent_sessions.hot_switch_agent_model(
        sid,
        CurrentUser("user:alice", "alice"),
        "codex",
        "gpt-new",
        "another-provider",
    )

    assert result["success"] is False
    assert result["requiresRestart"] is True
    assert result["requiredEndpoint"] == "model-switch"
    assert stored["provider"] == "ebill"
    assert calls == []


def test_hot_model_switch_clears_new_model_on_command_failure(monkeypatch, tmp_path):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    calls = []
    stored = {"base_url": "https://old.example/v1", "api_key": "old-key", "provider": "ebill"}
    sid = "66666666-6666-6666-6666-666666666666"
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda _sid, harness=None: {
        "sessionId": sid, "harness": "codex", "tmuxSession": "codex-hot-fail", "cwd": str(tmp_path), "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda meta, user: False)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda meta, user: True)
    monkeypatch.setattr(agent_sessions, "get_owner_config", lambda owner, harness: dict(stored))
    monkeypatch.setattr(agent_sessions, "set_owner_config", lambda owner, harness, values: (calls.append(("set", dict(values))), stored.update(values)))
    monkeypatch.setattr(agent_sessions, "clear_owner_config", lambda owner, harness, key: (calls.append(("clear", key)), stored.pop(key, None)))
    monkeypatch.setattr(agent_sessions, "launch_env", lambda owner, harness, cwd: {})
    monkeypatch.setattr(agent_sessions.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    monkeypatch.setattr("moss.session_manager.send_tmux_prompt", lambda tmux, text: {"success": False, "error": "unsupported model"})

    result = agent_sessions.hot_switch_agent_model(sid, CurrentUser("user:alice", "alice"), "codex", "gpt-new")

    assert result["success"] is False
    assert stored == {"base_url": "https://old.example/v1", "api_key": "old-key", "provider": "ebill"}
    assert ("clear", "model") in calls


def test_claude_and_codex_model_probe_uses_owner_key_without_leaking_it(tmp_path, monkeypatch):
    import asyncio

    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    agent_secrets.set_owner_config("user:alice", "claude", {
        "base_url": "https://ebill.example",
        "api_key": "sk-claude-secret",
        "model": "claude-sonnet",
    })
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid, "harness": harness, "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda meta, user: False)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda meta, user: True)

    class FakeSession:
        trust_env = True

        def get(self, url, headers, timeout):
            assert url == "https://ebill.example/v1/models"
            assert headers == {"Authorization": "Bearer sk-claude-secret"}
            assert timeout == 8
            return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "claude-sonnet"}, {"id": "gpt-image-2"}]})

    monkeypatch.setattr(agent_sessions.requests, "Session", FakeSession)
    result = agent_sessions.probe_harness_models(
        "claude-session", CurrentUser("user:alice", "alice"), "claude", api_key="***"
    )

    assert result["success"] is True
    assert result["models"] == ["claude-sonnet"]
    assert result["filtered"] == 1
    assert "sk-claude-secret" not in json.dumps(result)


def test_codex_model_probe_uses_session_owner_config_and_accepts_unlisted_callable_model(monkeypatch):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    owners = []
    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid,
        "harness": harness,
        "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda _meta, _user: True)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda _meta, _user: True)

    def owner_config(owner, _harness):
        owners.append(owner)
        return {"provider": "ebill", "base_url": "https://ebill.example", "api_key": "saved-secret"}

    monkeypatch.setattr(agent_sessions, "get_owner_config", owner_config)

    class FakeSession:
        trust_env = True

        def get(self, url, headers, timeout):
            assert url == "https://ebill.example/v1/models"
            assert headers["Authorization"] == "Bearer saved-secret"
            return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "gpt-listed"}]})

        def post(self, url, headers, json, timeout):
            assert url == "https://ebill.example/v1/responses"
            assert json["model"] == "gpt-unlisted-alias"
            return SimpleNamespace(status_code=200, json=lambda: {"output": [{"type": "message"}]})

    monkeypatch.setattr(agent_sessions.requests, "Session", FakeSession)
    result = agent_sessions.probe_harness_models(
        "codex-session",
        CurrentUser("user:admin", "admin", True),
        "codex",
        model="gpt-unlisted-alias",
        verify_model=True,
    )

    assert owners == ["user:alice"]
    assert result["success"] is True
    assert result["verifiedModel"] == "gpt-unlisted-alias"
    assert result["modelCallable"] is True
    assert result["modelListed"] is False
    assert result["models"] == ["gpt-listed", "gpt-unlisted-alias"]
    assert "saved-secret" not in json.dumps(result)


def test_codex_model_probe_treats_listed_model_503_as_transient(monkeypatch):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid,
        "harness": harness,
        "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda _meta, _user: True)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda _meta, _user: True)
    monkeypatch.setattr(agent_sessions, "get_owner_config", lambda _owner, _harness: {
        "provider": "ebill", "base_url": "https://ebill.example", "api_key": "saved-secret",
    })

    class FakeSession:
        trust_env = True

        def get(self, url, headers, timeout):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "gpt-listed"}]})

        def post(self, url, headers, json, timeout):
            assert json["model"] == "gpt-listed"
            return SimpleNamespace(status_code=503, json=lambda: {"error": {"message": "busy"}})

    monkeypatch.setattr(agent_sessions.requests, "Session", FakeSession)
    result = agent_sessions.probe_harness_models(
        "codex-session",
        CurrentUser("user:alice", "alice"),
        "codex",
        model="gpt-listed",
        verify_model=True,
    )

    assert result["success"] is True
    assert result["preflightTransient"] is True
    assert result["statusCode"] == 503
    assert result["modelCallable"] is False
    assert result["modelListed"] is True
    assert result["verifiedModel"] == ""
    assert "saved-secret" not in json.dumps(result)


def test_codex_model_probe_keeps_unlisted_model_503_blocking(monkeypatch):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid,
        "harness": harness,
        "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda _meta, _user: True)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda _meta, _user: True)
    monkeypatch.setattr(agent_sessions, "get_owner_config", lambda _owner, _harness: {
        "provider": "ebill", "base_url": "https://ebill.example", "api_key": "saved-secret",
    })

    class FakeSession:
        trust_env = True

        def get(self, url, headers, timeout):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "gpt-listed"}]})

        def post(self, url, headers, json, timeout):
            return SimpleNamespace(status_code=503, json=lambda: {"error": {"message": "busy"}})

    monkeypatch.setattr(agent_sessions.requests, "Session", FakeSession)
    result = agent_sessions.probe_harness_models(
        "codex-session",
        CurrentUser("user:alice", "alice"),
        "codex",
        model="gpt-unlisted",
        verify_model=True,
    )

    assert result["success"] is False
    assert result["statusCode"] == 503
    assert result["failedStage"] == "model-call"


def test_codex_model_search_filters_ebill_catalog_by_sk_pools(monkeypatch):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid, "harness": harness, "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda _meta, _user: False)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda _meta, _user: True)
    monkeypatch.setattr(agent_sessions, "get_owner_config", lambda _owner, _harness: {
        "provider": "ebill", "base_url": "http://gateway.example/v1", "api_key": "saved-secret",
    })

    class FakeSession:
        trust_env = True

        def get(self, url, headers=None, timeout=None):
            if url == "http://gateway.example/v1/models":
                return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "gpt-5.5"}]})
            if url.endswith("/user/api/available-pools"):
                assert headers == {"Authorization": "Bearer saved-secret"}
                return SimpleNamespace(status_code=200, json=lambda: [{"name": "public"}])
            assert url.endswith("/admin/api/models")
            return SimpleNamespace(status_code=200, json=lambda: {
                "total": 838,
                "models": [
                    {"model_id": "gpt-5.6-sol", "pool_names": ["public"], "recent_1h_requests": 16000},
                    {"model_id": "gpt-5.6-private", "pool_names": ["private"], "recent_1h_requests": 1},
                    {"model_id": "deepseek-v4-pro", "pool_names": ["public"], "recent_1h_requests": 100},
                ],
            })

    monkeypatch.setattr(agent_sessions.requests, "Session", FakeSession)
    result = agent_sessions.probe_harness_models(
        "codex-session", CurrentUser("user:alice", "alice"), "codex", search="gpt56"
    )

    assert result["success"] is True
    assert result["models"] == ["gpt-5.6-sol"]
    assert result["catalogSearched"] is True
    assert result["catalogTotal"] == 838


def test_codex_model_search_returns_zero_candidates_without_provider_error(monkeypatch):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid, "harness": harness, "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda _meta, _user: False)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda _meta, _user: True)
    monkeypatch.setattr(agent_sessions, "get_owner_config", lambda _owner, _harness: {
        "base_url": "https://gateway.example/v1", "api_key": "saved-secret",
    })

    class FakeSession:
        trust_env = True

        def get(self, url, headers, timeout):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [{"id": "gpt-listed"}]})

    monkeypatch.setattr(agent_sessions.requests, "Session", FakeSession)
    result = agent_sessions.probe_harness_models(
        "codex-session", CurrentUser("user:alice", "alice"), "codex", search="no-such-model"
    )

    assert result["success"] is True
    assert result["models"] == []
    assert result["search"] == "no-such-model"


def test_codex_model_switch_preflight_failure_preserves_session(monkeypatch, tmp_path):
    import asyncio

    sid = "70707070-7070-7070-7070-707070707070"
    calls = []

    async def target(_sid, _harness):
        return ({
            "sessionId": sid,
            "cwd": str(tmp_path),
            "ownerUserId": "user:alice",
            "kind": "codex",
        }, "codex-preflight-test")

    monkeypatch.setattr(sessions_api, "_resumable_target", target)
    monkeypatch.setattr(sessions_api, "can_write_session", lambda _meta, _user: True)
    monkeypatch.setattr(sessions_api, "get_owner_config", lambda _owner, _harness: {
        "base_url": "https://old.example/v1",
        "api_key": "old-key",
        "model": "old-model",
        "provider": "ebill",
    })
    monkeypatch.setattr(sessions_api, "probe_harness_models", lambda *args: {
        "success": False,
        "error": "Model preflight returned HTTP 401",
        "failedStage": "model-call",
    })
    monkeypatch.setattr(sessions_api, "set_owner_config", lambda *args: calls.append("config"))
    monkeypatch.setattr(sessions_api, "kill_tmux_session", lambda *args: calls.append("kill"))

    response = asyncio.run(sessions_api.switch_session_model(
        sid,
        _json_request({"harness": "codex", "model": "gpt-new", "api_key": "bad-key"}),
    ))
    payload = json.loads(response.body)

    assert response.status_code == 400
    assert payload["failedStage"] == "model-preflight"
    assert payload["sessionPreserved"] is True
    assert calls == []


def test_agent_settings_api_drives_claude_launch_env(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    monkeypatch.setattr(agent_secrets, "GLOBAL_CLAUDE_SETTINGS", str(tmp_path / "home" / ".claude" / "settings.json"))

    body = settings_api.AgentConfig(
        claude_base_url="https://claude-owner.example",
        claude_api_key="sk-owner-claude",
        claude_model="claude-owner-model",
        claude_context_window="1000000",
    )

    import asyncio

    response = asyncio.run(settings_api.set_agent_settings(body, _request()))
    payload = json.loads(response.body)
    env = agent_secrets.launch_env("user:alice", "claude", str(tmp_path))

    assert response.status_code == 200
    assert payload["ok"] is True
    assert env["ANTHROPIC_BASE_URL"] == "https://claude-owner.example"
    assert env["ANTHROPIC_MODEL"] == "claude-owner-model[1m]"
    assert env["CLAUDE_CONFIG_DIR"].endswith("/claude")
    assert env["ANTHROPIC_CONFIG_DIR"] == env["CLAUDE_CONFIG_DIR"]
    assert "ANTHROPIC_AUTH_TOKEN" not in env

    settings = json.load(open(os.path.join(env["CLAUDE_CONFIG_DIR"], "settings.json")))
    helper = settings["apiKeyHelper"]
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "https://claude-owner.example"
    assert settings["env"]["ANTHROPIC_MODEL"] == "claude-owner-model[1m]"
    assert os.access(helper, os.X_OK)
    assert open(helper).read().count("sk-owner-claude") == 1


def test_agent_settings_api_drives_hermes_launch_env(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))

    body = settings_api.AgentConfig(
        hermes_base_url="https://hermes-owner.example/v1",
        hermes_api_key="sk-owner-hermes",
        hermes_model="gemini-4-neon",
        hermes_provider="custom",
    )

    saved = asyncio.run(settings_api.set_agent_settings(body, _request()))
    loaded = asyncio.run(settings_api.get_agent_settings(_request()))
    env = agent_secrets.launch_env("user:alice", "hermes", str(tmp_path))
    payload = json.loads(loaded.body)

    assert saved.status_code == 200
    assert "dsh" not in payload
    assert payload["hermes"]["base_url"] == "https://hermes-owner.example/v1"
    assert payload["hermes"]["api_key"] == "sk-o...rmes"
    assert payload["hermes"]["has_api_key"] is True
    assert payload["hermes"]["model"] == "gemini-4-neon"
    assert payload["hermes"]["provider"] == "custom"
    assert env["MOSS_HERMES_BASE_URL"] == "https://hermes-owner.example/v1"
    assert env["MOSS_HERMES_API_KEY"] == "sk-owner-hermes"
    assert env["MOSS_HERMES_MODEL"] == "gemini-4-neon"
    assert env["MOSS_HERMES_PROVIDER"] == "custom"


def test_legacy_create_session_accepts_hermes_and_rejects_removed_dsh(monkeypatch, tmp_path):
    import asyncio

    calls = []

    def fake_create(name, cwd, resume, dangerous, agent_type, owner_user_id, owner_username, initial_prompt=None, *args, **kwargs):
        calls.append({
            "name": name,
            "cwd": cwd,
            "resume": resume,
            "dangerous": dangerous,
            "agent_type": agent_type,
            "owner_user_id": owner_user_id,
            "owner_username": owner_username,
            "initial_prompt": initial_prompt,
            "kwargs": kwargs,
        })
        return {"success": True, "name": "hermes-api", "sessionId": "local-hermes-1", "agentType": "hermes"}

    monkeypatch.setattr(sessions_api, "create_tmux_session", fake_create)
    monkeypatch.setattr(sessions_api, "set_tmux_owner", lambda *args: None)

    rejected = asyncio.run(sessions_api.create_session(_json_request({
        "agentType": "dsh",
        "name": "dsh-api",
        "workDir": str(tmp_path),
    })))
    assert rejected.status_code == 400

    response = asyncio.run(sessions_api.create_session(_json_request({
        "agentType": "hermes",
        "name": "hermes-api",
        "workDir": str(tmp_path),
        "resumeSessionId": "local-hermes-1",
        "prompt": "do the work",
        "dangerousMode": True,
    })))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert calls[0]["agent_type"] == "hermes"
    assert calls[0]["initial_prompt"] == "do the work"
    assert calls[0]["resume"] == "local-hermes-1"
    assert payload["sessionId"] == "local-hermes-1"


def test_history_store_status_returns_json_when_db_is_bad(monkeypatch):
    import asyncio

    monkeypatch.setenv("MOSS_SESSION_HISTORY_STORE_ENABLED", "1")
    monkeypatch.setattr(
        "moss.api.agent.get_store_status",
        lambda: (_ for _ in ()).throw(RuntimeError("database disk image is malformed")),
    )

    from moss.api.agent import history_store_status

    response = asyncio.run(history_store_status())
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload["error"] == "database disk image is malformed"
    assert payload["sessionCount"] == 0


# --- Session-independent model probe (Settings default-model dropdown) ---

def test_probe_harness_models_list_strips_kiro_and_filters_by_endpoint(tmp_path, monkeypatch):
    from moss.services import agent_sessions

    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    agent_secrets.set_owner_config("user:alice", "claude", {
        "base_url": "https://ebill.example",
        "api_key": "sk-claude-secret",
        "model": "claude-opus-4-6",
    })

    class FakeSession:
        trust_env = True

        def get(self, url, headers, timeout):
            assert url == "https://ebill.example/v1/models"
            assert headers == {"Authorization": "Bearer sk-claude-secret"}
            assert timeout == 8
            return SimpleNamespace(status_code=200, json=lambda: {"data": [
                {"id": "claude-sonnet-5-kiro", "supported_endpoint_types": ["anthropic"]},
                {"id": "claude-opus-4-6", "supported_endpoint_types": ["anthropic"]},
                {"id": "gpt-5.5", "supported_endpoint_types": ["openai"]},
                {"id": "text-embedding-3-large", "supported_endpoint_types": ["openai"]},
                {"id": "claude-image-2", "supported_endpoint_types": ["anthropic"]},
                {"id": "claude-image-kiro", "supported_endpoint_types": []},
            ]})

    monkeypatch.setattr(agent_sessions.requests, "Session", FakeSession)
    result = agent_sessions.probe_harness_models_list(harness="claude", owner_user_id="user:alice")

    assert result["success"] is True
    # -kiro proxy suffix stripped, only anthropic endpoint models; non-agent
    # models filtered out even when the gateway advertises anthropic support.
    assert result["models"] == ["claude-sonnet-5", "claude-opus-4-6"]
    assert result["filtered"] == 1
    assert "sk-claude-secret" not in json.dumps(result)


def test_probe_harness_models_list_codex_excludes_claude_models(tmp_path, monkeypatch):
    from moss.services import agent_sessions

    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))
    agent_secrets.set_owner_config("user:alice", "codex", {
        "base_url": "https://ebill.example/v1",
        "api_key": "sk-codex-secret",
    })

    class FakeSession:
        trust_env = True

        def get(self, url, headers, timeout):
            return SimpleNamespace(status_code=200, json=lambda: {"data": [
                {"id": "gpt-5.5", "supported_endpoint_types": ["openai"]},
                {"id": "claude-sonnet-5", "supported_endpoint_types": ["openai"]},
                {"id": "deepseek-v4-pro", "supported_endpoint_types": ["openai"]},
                {"id": "text-embedding-3-large", "supported_endpoint_types": ["openai"]},
            ]})

    monkeypatch.setattr(agent_sessions.requests, "Session", FakeSession)
    result = agent_sessions.probe_harness_models_list(harness="codex", owner_user_id="user:alice")

    assert result["success"] is True
    # claude models are excluded for codex even when the proxy advertises openai
    assert result["models"] == ["gpt-5.5", "deepseek-v4-pro"]
    assert "claude" not in " ".join(result["models"])


def test_probe_harness_models_list_requires_base_url_and_key(tmp_path, monkeypatch):
    from moss.services import agent_sessions

    monkeypatch.setattr(agent_secrets, "SECRETS_DIR", str(tmp_path / "moss"))
    monkeypatch.setattr(agent_secrets, "SECRETS_FILE", str(tmp_path / "moss" / "agent_secrets.enc"))
    monkeypatch.setattr(agent_secrets, "AGENT_HOMES_DIR", str(tmp_path / "moss" / "agent_homes"))

    result = agent_sessions.probe_harness_models_list(harness="claude", owner_user_id="user:alice")
    assert result["success"] is False
    assert "base URL" in result["error"]

    result = agent_sessions.probe_harness_models_list(harness="grok", owner_user_id="user:alice")
    assert result["success"] is False
    assert "Claude Code and Codex only" in result["error"]


def test_probe_harness_models_delegates_to_session_independent_core(monkeypatch):
    from moss.auth import CurrentUser
    from moss.services import agent_sessions

    monkeypatch.setattr(agent_sessions, "get_agent_session", lambda sid, harness=None: {
        "sessionId": sid, "harness": harness, "ownerUserId": "user:alice",
    })
    monkeypatch.setattr(agent_sessions, "can_manage_session", lambda _meta, _user: False)
    monkeypatch.setattr(agent_sessions, "can_write_session", lambda _meta, _user: True)

    captured = {}

    def fake_list(harness, base_url="", api_key="", model="", verify_model=False, search="", owner_user_id=""):
        captured.update(harness=harness, owner=owner_user_id, model=model)
        return {"success": True, "models": ["claude-opus-4-6"]}

    monkeypatch.setattr(agent_sessions, "probe_harness_models_list", fake_list)
    result = agent_sessions.probe_harness_models(
        "claude-session", CurrentUser("user:admin", "admin", True), "claude", model="claude-opus-4-6"
    )

    assert result["success"] is True
    assert captured == {"harness": "claude", "owner": "user:alice", "model": "claude-opus-4-6"}


def test_agent_settings_models_endpoint_probes_owner_gateway(monkeypatch):
    import asyncio

    from moss.api import settings as settings_api_mod
    from moss.services import agent_sessions

    captured = {}

    def fake_list(harness, base_url="", api_key="", model="", verify_model=False, search="", owner_user_id=""):
        captured.update(harness=harness, owner=owner_user_id)
        return {"success": True, "models": ["claude-sonnet-5", "claude-opus-4-6"], "total": 2, "filtered": 0, "latencyMs": 12}

    monkeypatch.setattr(agent_sessions, "probe_harness_models_list", fake_list)
    response = asyncio.run(settings_api_mod.probe_agent_models(
        settings_api_mod.AgentModelsProbe(harness="claude"), _json_request({})
    ))
    payload = json.loads(response.body)

    assert response.status_code == 200
    assert payload["success"] is True
    assert payload["models"] == ["claude-sonnet-5", "claude-opus-4-6"]
    assert captured["owner"] == "user:alice"
    assert captured["harness"] == "claude"


def test_agent_settings_models_endpoint_returns_400_on_probe_failure(monkeypatch):
    import asyncio

    from moss.api import settings as settings_api_mod
    from moss.services import agent_sessions

    monkeypatch.setattr(
        agent_sessions, "probe_harness_models_list",
        lambda **kw: {"success": False, "error": "API base URL is required"},
    )
    response = asyncio.run(settings_api_mod.probe_agent_models(
        settings_api_mod.AgentModelsProbe(harness="claude"), _json_request({})
    ))

    assert response.status_code == 400
    payload = json.loads(response.body)
    assert payload["success"] is False
    assert "base URL" in payload["error"]


def test_agent_settings_agy_masked_key_survives_save_and_can_be_cleared(tmp_path,monkeypatch):
    import asyncio
    monkeypatch.setattr(agent_secrets,'SECRETS_DIR',str(tmp_path/'moss'))
    monkeypatch.setattr(agent_secrets,'SECRETS_FILE',str(tmp_path/'moss/agent_secrets.enc'))
    monkeypatch.setattr(agent_secrets,'AGENT_HOMES_DIR',str(tmp_path/'moss/agent_homes'))
    saved=asyncio.run(settings_api.set_agent_settings(settings_api.AgentConfig(
        agy_api_key='test-owner-agy-key',agy_model='gemini-test'),_request()))
    assert saved.status_code==200
    loaded=json.loads(asyncio.run(settings_api.get_agent_settings(_request())).body)['agy']
    assert loaded['has_api_key'] and loaded['api_key']!='test-owner-agy-key'
    asyncio.run(settings_api.set_agent_settings(settings_api.AgentConfig(
        agy_api_key=loaded['api_key'],agy_model='gemini-updated'),_request()))
    env=agent_secrets.launch_env('user:alice','agy',str(tmp_path))
    assert env['GEMINI_API_KEY']=='test-owner-agy-key'
    assert env['MOSS_AGY_MODEL']=='gemini-updated'
    asyncio.run(settings_api.set_agent_settings(settings_api.AgentConfig(agy_model=''),_request()))
    assert agent_secrets.get_owner_config('user:alice','agy')['api_key']=='test-owner-agy-key'
    assert 'MOSS_AGY_MODEL' not in agent_secrets.launch_env('user:alice','agy',str(tmp_path))
    asyncio.run(settings_api.set_agent_settings(settings_api.AgentConfig(agy_api_key=''),_request()))
    assert 'GEMINI_API_KEY' not in agent_secrets.launch_env('user:alice','agy',str(tmp_path))
