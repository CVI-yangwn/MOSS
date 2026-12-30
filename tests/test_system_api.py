import asyncio
import json

from starlette.requests import Request

from moss.api import system as system_api


def _request(username: str = "opsadmin", user_id: str = "user:opsadmin") -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/system/restart",
        "headers": [
            (b"x-moss-username", username.encode()),
            (b"x-moss-user-id", user_id.encode()),
        ],
        "server": ("testserver", 8602),
        "scheme": "http",
        "query_string": b"",
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def test_restart_moss_requires_admin():
    response = asyncio.run(system_api.restart_moss(_request("alice", "user:alice")))
    payload = json.loads(response.body)

    assert response.status_code == 403
    assert payload["success"] is False


def test_restart_moss_spawns_detached_restart(monkeypatch, tmp_path):
    monkeypatch.setenv("MOSS_ADMIN_USERS", "opsadmin")
    script = tmp_path / "scripts" / "restart_moss.sh"
    script.parent.mkdir()
    script.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    calls = []

    class Proc:
        pass

    def fake_popen(args, **kwargs):
        calls.append((args, kwargs))
        return Proc()

    monkeypatch.setattr(system_api, "__file__", str(tmp_path / "moss" / "api" / "system.py"))
    monkeypatch.setattr(system_api.subprocess, "Popen", fake_popen)

    response = asyncio.run(system_api.restart_moss(_request()))
    payload = json.loads(response.body)

    assert response.status_code == 202
    assert payload["success"] is True
    assert payload["port"] == "8602"
    assert calls
    assert calls[0][1]["start_new_session"] is True
    assert calls[0][1]["env"]["MOSS_PORT"] == "8602"
