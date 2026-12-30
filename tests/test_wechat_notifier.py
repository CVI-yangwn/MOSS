import asyncio
import os
import stat

import pytest
from fastapi.testclient import TestClient

from moss.app import app
from moss.services import wechat_notifier


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _isolated_wechat_store(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSS_HOME", str(tmp_path))
    wechat_notifier.reset_for_tests()
    yield
    wechat_notifier.reset_for_tests()


def test_wechat_config_persistence_redaction_and_validation(tmp_path):
    default_cfg = wechat_notifier.get_wechat_config("user:alice")
    assert default_cfg["enabled"] is False
    assert default_cfg["provider"] == "pushplus"
    assert default_cfg["has_secret"] is False

    # Cannot enable without a secret
    with pytest.raises(ValueError, match="Token"):
        wechat_notifier.set_wechat_config("user:alice", enabled=True)

    # SSRF guard: WeCom webhook must point to qyapi.weixin.qq.com
    with pytest.raises(ValueError, match="qyapi.weixin.qq.com"):
        wechat_notifier.set_wechat_config(
            "user:alice",
            provider="wecom",
            secret="https://evil.example.com/hook?key=123",
            enabled=True,
        )

    saved = wechat_notifier.set_wechat_config(
        "user:alice",
        provider="pushplus",
        secret="pp_secret_token_1234567890",
        enabled=True,
        public_url="http://10.0.0.1:8866/",
    )
    assert saved["enabled"] is True
    assert saved["has_secret"] is True
    assert saved["secret_preview"] == "pp_s...7890"
    assert "secret" not in saved
    assert saved["public_url"] == "http://10.0.0.1:8866"

    enc_path = tmp_path / "wechat_notify.enc"
    assert enc_path.is_file()
    assert stat.S_IMODE(os.stat(enc_path).st_mode) == 0o600
    assert b"pp_secret_token_1234567890" not in enc_path.read_bytes()

    # Updating toggles with empty secret preserves existing secret
    updated = wechat_notifier.set_wechat_config(
        "user:alice",
        only_when_away=True,
        secret="",
    )
    assert updated["only_when_away"] is True
    assert updated["has_secret"] is True
    assert wechat_notifier.get_wechat_config("user:alice", include_secret=True)["secret"] == "pp_secret_token_1234567890"


def test_send_wechat_message_all_providers_and_secret_scrubbing(monkeypatch):
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json))
        if "pushplus.plus" in url:
            return _FakeResp(200, {"code": 200, "msg": "ok"})
        if "sctapi.ftqq.com" in url or "push.ft07.com" in url:
            return _FakeResp(200, {"code": 0, "message": "success"})
        if "qyapi.weixin.qq.com" in url:
            return _FakeResp(200, {"errcode": 0, "errmsg": "ok"})
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(wechat_notifier.requests, "post", fake_post)

    assert wechat_notifier.send_wechat_message("pushplus", "tok_abc12345", "T1", "Body 1") == {"ok": True}
    assert calls[-1][0] == "https://www.pushplus.plus/send"
    assert calls[-1][1]["template"] == "markdown"

    assert wechat_notifier.send_wechat_message("serverchan", "SCT12345key", "T2", "Body 2") == {"ok": True}
    assert calls[-1][0] == "https://sctapi.ftqq.com/SCT12345key.send"

    assert wechat_notifier.send_wechat_message("serverchan", "sctp9876tAbCdEf", "T3", "Body 3") == {"ok": True}
    assert calls[-1][0] == "https://9876.push.ft07.com/send/sctp9876tAbCdEf.send"

    wecom_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=my-secret-key"
    assert wechat_notifier.send_wechat_message("wecom", wecom_url, "T4", "Body 4") == {"ok": True}
    assert calls[-1][0] == wecom_url
    assert calls[-1][1]["msgtype"] == "markdown"

    # Exception messages must never leak the raw secret
    def exploding_post(url, json=None, timeout=None):
        raise RuntimeError(f"connection reset for {url}")

    monkeypatch.setattr(wechat_notifier.requests, "post", exploding_post)
    failed = wechat_notifier.send_wechat_message("serverchan", "SCT_SUPER_SECRET_999", "T5", "Body 5")
    assert failed["ok"] is False
    assert "SCT_SUPER_SECRET_999" not in failed["error"]


def test_dispatch_event_owner_isolation_dedupe_and_viewing_suppression(monkeypatch):
    sent_messages = []

    def fake_send(provider, secret, title, md_body):
        sent_messages.append((provider, secret, title, md_body))
        return {"ok": True}

    monkeypatch.setattr(wechat_notifier, "send_wechat_message", fake_send)

    wechat_notifier.set_wechat_config(
        "user:alice",
        provider="pushplus",
        secret="alice_token_123456",
        enabled=True,
        notify_completed=True,
        notify_waiting=False,
        only_when_away=True,
        public_url="http://192.0.2.10:8866",
    )
    wechat_notifier.set_wechat_config(
        "user:bob",
        provider="serverchan",
        secret="SCTbob123456",
        enabled=True,
    )

    # Alice is currently viewing session s1 -> suppressed by only_when_away
    wechat_notifier.record_viewing("user:alice", ["s1"])
    ev1 = {
        "id": "ev-1",
        "type": "session.completed",
        "ownerUserId": "user:alice",
        "sessionId": "s1",
        "localSessionId": "s1",
        "harness": "agy",
        "sessionName": "moss",
        "tmuxWindowName": "main",
        "summary": "全部测试已通过。",
    }
    assert asyncio.run(wechat_notifier.dispatch_event(ev1)) == 0
    assert sent_messages == []

    # Alice navigates away -> delivered once, Bob does NOT receive Alice's private event
    wechat_notifier.record_viewing("user:alice", [])
    assert asyncio.run(wechat_notifier.dispatch_event(ev1)) == 1
    assert len(sent_messages) == 1
    provider, secret, title, md_body = sent_messages[0]
    assert provider == "pushplus"
    assert secret == "alice_token_123456"
    assert "moss" in title and "任务完成" in title
    assert "Antigravity" in md_body
    assert "http://192.0.2.10:8866/?session=s1&harness=agy" in md_body

    # Duplicate event id is ignored
    assert asyncio.run(wechat_notifier.dispatch_event(ev1)) == 0
    assert len(sent_messages) == 1

    # Alice disabled waiting alerts -> waiting event skipped
    ev_wait = {
        "id": "ev-wait",
        "type": "session.waiting",
        "ownerUserId": "user:alice",
        "sessionId": "s2",
        "harness": "claude",
        "sessionName": "demo",
        "waitingLabel": "等待确认",
    }
    assert asyncio.run(wechat_notifier.dispatch_event(ev_wait)) == 0


def test_desktop_active_suppresses_all_sessions_and_isolates_multiple_tabs(monkeypatch):
    sent = []
    monkeypatch.setattr(
        wechat_notifier,
        "send_wechat_message",
        lambda prov, sec, title, body: sent.append((prov, title, body)) or {"ok": True},
    )
    wechat_notifier.set_wechat_config(
        "user:alice",
        provider="pushplus",
        secret="alice_token_123456",
        enabled=True,
        only_when_away=True,
    )

    # Tab A is active on desktop viewing session s1 (or even Settings page with sessionIds=[])
    wechat_notifier.record_viewing("user:alice", ["s1"], client_id="tab-a", desktop_active=True)
    # Tab B is hidden/blurred in background and clears itself -> MUST NOT wipe Tab A!
    wechat_notifier.record_viewing("user:alice", [], client_id="tab-b", desktop_active=False)
    # Mobile browser with desktop_active=False also must not disturb Tab A
    wechat_notifier.record_viewing("user:alice", ["s2"], client_id="phone-1", desktop_active=False)

    # Background session s2 completes while Alice is active on desktop -> suppressed!
    ev_s2 = {
        "id": "ev-bg-s2",
        "type": "session.completed",
        "ownerUserId": "user:alice",
        "sessionId": "s2",
        "localSessionId": "s2",
        "harness": "agy",
        "sessionName": "bg-task",
    }
    assert asyncio.run(wechat_notifier.dispatch_event(ev_s2)) == 0
    assert sent == []

    # Even when Tab A is on Settings page (sessionIds=[], desktop_active=True), still suppressed
    wechat_notifier.record_viewing("user:alice", [], client_id="tab-a", desktop_active=True)
    assert asyncio.run(wechat_notifier.dispatch_event(ev_s2)) == 0
    assert sent == []

    # Tab A goes away (hidden or >2min idle -> desktop_active=False) -> now WeChat delivers!
    wechat_notifier.record_viewing("user:alice", [], client_id="tab-a", desktop_active=False)
    assert asyncio.run(wechat_notifier.dispatch_event(ev_s2)) == 1
    assert len(sent) == 1


def test_alerts_viewing_api_forwards_client_id_and_desktop_active(monkeypatch):
    client = TestClient(app)
    headers = {"X-MOSS-User-Id": "user:alice", "X-MOSS-Username": "alice"}

    r1 = client.post(
        "/api/alerts/viewing",
        headers=headers,
        json={"sessionIds": [], "harness": "agy", "clientId": "tab-1", "desktopActive": True},
    )
    assert r1.status_code == 200
    assert wechat_notifier.is_owner_viewing("user:alice") is True

    # Another tab clearing does not cancel tab-1
    r2 = client.post(
        "/api/alerts/viewing",
        headers=headers,
        json={"sessionIds": [], "harness": "claude", "clientId": "tab-2", "desktopActive": False},
    )
    assert r2.status_code == 200
    assert wechat_notifier.is_owner_viewing("user:alice") is True

    # tab-1 leaving clears desktop active state
    r3 = client.post(
        "/api/alerts/viewing",
        headers=headers,
        json={"sessionIds": [], "harness": "agy", "clientId": "tab-1", "desktopActive": False},
    )
    assert r3.status_code == 200
    assert wechat_notifier.is_owner_viewing("user:alice") is False


def test_delayed_escalation_cancels_on_any_moss_activity_and_escalates_when_away(monkeypatch):
    sent = []
    monkeypatch.setattr(
        wechat_notifier,
        "send_wechat_message",
        lambda prov, sec, title, body: sent.append((prov, title, body)) or {"ok": True},
    )
    monkeypatch.setattr(wechat_notifier, "_ESCALATION_DELAY_SECONDS", 0.15)
    wechat_notifier.set_wechat_config(
        "user:alice",
        provider="pushplus",
        secret="alice_token_123456",
        enabled=True,
        only_when_away=True,
    )

    ev_a = lambda eid: {
        "id": eid,
        "type": "session.completed",
        "ownerUserId": "user:alice",
        "sessionId": "sess-a",
        "localSessionId": "sess-a",
        "harness": "claude",
        "sessionName": "proj-a",
    }

    # 1. User actively working in another session (sess-b, 15s ago) -> suppressed immediately, 0 WeChat!
    wechat_notifier.record_viewing(
        "user:alice", ["sess-b"], client_id="tab-1",
        desktop_open=True, visible=True, last_activity_age_sec=15,
    )
    assert asyncio.run(wechat_notifier.dispatch_event(ev_a("ev-active-other"))) == 0
    assert sent == []

    # 2. Desktop tab open but idle/background (120s since last MOSS interaction),
    #    user returns & touches ANY session during escalation window -> cancelled!
    wechat_notifier.record_viewing(
        "user:alice", ["sess-b"], client_id="tab-1",
        desktop_open=True, visible=False, last_activity_age_sec=120,
    )

    async def _run_cancel_case():
        task = asyncio.create_task(wechat_notifier.dispatch_event(ev_a("ev-cancel-mid-delay")))
        await asyncio.sleep(0.03)
        wechat_notifier.record_viewing(
            "user:alice", ["sess-b"], client_id="tab-1",
            desktop_open=True, visible=True, last_activity_age_sec=0,
        )
        return await task

    assert asyncio.run(_run_cancel_case()) == 0
    assert sent == []

    # 3. Desktop tab open & idle (120s), user does NOT touch MOSS during escalation -> escalated & sent!
    wechat_notifier.reset_for_tests()
    wechat_notifier.record_viewing(
        "user:alice", ["sess-b"], client_id="tab-1",
        desktop_open=True, visible=False, last_activity_age_sec=120,
    )
    assert asyncio.run(wechat_notifier.dispatch_event(ev_a("ev-escalate-away"))) == 1
    assert len(sent) == 1

    # 4. Closing desktop tab mid-delay immediately escalates without waiting for full timeout.
    monkeypatch.setattr(wechat_notifier, "_ESCALATION_DELAY_SECONDS", 10.0)
    wechat_notifier.reset_for_tests()
    wechat_notifier.record_viewing(
        "user:alice", ["sess-b"], client_id="tab-1",
        desktop_open=True, visible=False, last_activity_age_sec=120,
    )

    async def _run_close_tab_case():
        task = asyncio.create_task(wechat_notifier.dispatch_event(ev_a("ev-close-mid-delay")))
        await asyncio.sleep(0.03)
        wechat_notifier.record_viewing(
            "user:alice", [], client_id="tab-1",
            desktop_open=False, visible=False, desktop_active=False,
        )
        return await asyncio.wait_for(task, timeout=1.0)

    assert asyncio.run(_run_close_tab_case()) == 1
    assert len(sent) == 2

    # 5. No desktop tab open at all -> sends immediately (0s delay even when delay=10s).
    assert asyncio.run(asyncio.wait_for(wechat_notifier.dispatch_event(ev_a("ev-no-tab")), timeout=1.0)) == 1
    assert len(sent) == 3


def test_wechat_notify_api_endpoints_and_test_button(monkeypatch):
    sent = []
    monkeypatch.setattr(
        wechat_notifier,
        "send_wechat_message",
        lambda prov, sec, title, body: sent.append((prov, sec, title, body)) or {"ok": True},
    )

    client = TestClient(app)
    headers = {"X-MOSS-User-Id": "user:alice", "X-MOSS-Username": "alice"}

    r0 = client.get("/api/settings/wechat-notify", headers=headers)
    assert r0.status_code == 200
    assert r0.json()["enabled"] is False

    # Test with unsaved secret before saving
    r_test = client.post(
        "/api/settings/wechat-notify/test",
        headers=headers,
        json={"provider": "pushplus", "secret": "unsaved_tok_98765432", "public_url": "http://10.0.0.2:8866"},
    )
    assert r_test.status_code == 200
    assert r_test.json()["ok"] is True
    assert sent[-1][0] == "pushplus"
    assert sent[-1][1] == "unsaved_tok_98765432"

    # Save config via API
    r_save = client.post(
        "/api/settings/wechat-notify",
        headers=headers,
        json={
            "enabled": True,
            "provider": "pushplus",
            "secret": "saved_tok_abcdef1234",
            "public_url": "http://10.0.0.2:8866",
        },
    )
    assert r_save.status_code == 200
    data = r_save.json()
    assert data["ok"] is True
    assert data["enabled"] is True
    assert data["has_secret"] is True
    assert "saved_tok_abcdef1234" not in str(data)

    # Test again using saved secret (blank secret in request)
    r_test2 = client.post(
        "/api/settings/wechat-notify/test",
        headers=headers,
        json={"provider": "pushplus", "secret": ""},
    )
    assert r_test2.status_code == 200
    assert sent[-1][1] == "saved_tok_abcdef1234"


def test_mcp_server_import_does_not_clobber_process_proxy_env(monkeypatch):
    import importlib
    import sys

    monkeypatch.setenv("http_proxy", "http://proxy.example:8128")
    monkeypatch.setenv("https_proxy", "http://proxy.example:8128")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,.internal.example")

    sys.modules.pop("moss.mcp_server", None)
    try:
        importlib.import_module("moss.mcp_server")
    except ModuleNotFoundError:
        pytest.skip("requires the `mcp` package (installed in the MOSS runtime venv)")

    assert os.environ.get("http_proxy") == "http://proxy.example:8128"
    assert os.environ.get("https_proxy") == "http://proxy.example:8128"
    assert ".internal.example" in os.environ.get("no_proxy", "")


def test_moss_port_script_prefers_current_user_over_other_users_moss(tmp_path):
    import subprocess
    from pathlib import Path

    # Fake ps + curl in a temporary bin dir so we can deterministically verify
    # multi-user port selection without touching real processes.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "id").write_text("#!/bin/bash\necho alice\n", encoding="utf-8")
    (bin_dir / "ps").write_text(
        "#!/bin/bash\n"
        "if [ \"$1\" = \"-u\" ] && [ \"$2\" = \"alice\" ]; then\n"
        "  echo '/home/alice/venv/bin/python -m uvicorn moss.app:app --host 0.0.0.0 --port 8866'\n"
        "else\n"
        "  echo '/root/venv/bin/python -m uvicorn moss.app:app --host 0.0.0.0 --port 8603'\n"
        "  echo '/home/alice/venv/bin/python -m uvicorn moss.app:app --host 0.0.0.0 --port 8866'\n"
        "fi\n",
        encoding="utf-8",
    )
    (bin_dir / "curl").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    for name in ("id", "ps", "curl"):
        os.chmod(bin_dir / name, 0o755)

    script = Path(__file__).resolve().parents[1] / "scripts" / "moss_port.sh"
    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "MOSS_HOME": str(tmp_path / ".moss"),
    }
    out = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, timeout=5)
    assert out.returncode == 0
    assert out.stdout.strip() == "http://127.0.0.1:8866"


def test_frontend_desktop_presence_state_and_embed_forwarding():
    import subprocess
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "moss" / "static" / "index.html").read_text(encoding="utf-8")
    fn_start = html.index("    function desktopPresenceState()")
    fn_end = html.index("    function isDesktopActiveNow()", fn_start)
    fn_code = html[fn_start:fn_end]

    script = (
        "const assert = require('node:assert/strict');\n"
        "let now = 1_000_000;\n"
        "Date.now = () => now;\n"
        "const sharedViewMode = false, embedMode = false, _isMobileBrowser = false;\n"
        "const isNarrowScreen = { value: false };\n"
        "const _DESKTOP_ACTIVE_WINDOW_MS = 60 * 1000;\n"
        "let _lastDesktopActivityAt = now;\n"
        "const document = { hidden: false };\n"
        + fn_code
        + "\n"
        # Visible and active (<60s)
        "assert.deepEqual(desktopPresenceState(), { open: true, visible: true, active: true, lastActivityAgeSec: 0 });\n"
        # Switched to another tab 10s ago -> still desktop open, active=true, age=10s
        "now += 10_000; document.hidden = true;\n"
        "assert.deepEqual(desktopPresenceState(), { open: true, visible: false, active: true, lastActivityAgeSec: 10 });\n"
        # After 90s total idle -> desktop still open, active=false, age=90s (triggers 45s server escalation)
        "now += 80_000;\n"
        "assert.deepEqual(desktopPresenceState(), { open: true, visible: false, active: false, lastActivityAgeSec: 90 });\n"
        "console.log('PRESENCE_OK');\n"
    )
    res = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=10)
    assert res.returncode == 0, res.stderr
    assert "PRESENCE_OK" in res.stdout
    # Split-pane embedded iframes must forward activity to parent tab.
    assert "_forwardEmbedActivity" in html
    assert "runWhenHidden: true" in html[html.index("function reportViewing()"):html.index("function _alertEvent(")]
