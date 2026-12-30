from collections import deque

from moss.services import hook_engine


def test_failure_then_success_writes_redacted_unified_rule(monkeypatch):
    learned = []
    session_id = "session-learning-test"
    hook_engine._session_buffers[session_id] = deque(maxlen=hook_engine._BUFFER_SIZE)
    monkeypatch.setattr("moss.services.rules.add_rule", lambda **kwargs: learned.append(kwargs))

    failed = {
        "tool": "Bash",
        "input_summary": "curl --token=super-secret http://localhost:8123",
        "success": False,
        "error_sig": "connection refused token=super-secret",
    }
    succeeded = {
        "tool": "Bash",
        "input_summary": "curl --token=super-secret http://10.0.0.2:8123",
        "success": True,
    }
    hook_engine._session_buffers[session_id].append(failed)
    hook_engine._session_buffers[session_id].append(succeeded)

    hook_engine._try_extract_signal(session_id, succeeded)

    assert len(learned) == 1
    assert learned[0]["source"] == "hook-engine/failure-success"
    assert learned[0]["confidence"] == 0.45
    assert "super-secret" not in learned[0]["pattern"]
    assert "super-secret" not in learned[0]["strategy"]
    assert "[REDACTED]" in learned[0]["strategy"]
