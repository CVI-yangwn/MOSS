"""Idle/busy detection across every TUI harness MOSS drives.

The global activity monitor turns check_tmux_idle transitions into
``session.completed`` events (notifications, TTS, finish guard), so a heuristic
that only understands Claude's footer leaves pi/codex sessions permanently
"busy" and they never report completion.
"""

from types import SimpleNamespace

from moss import session_manager as sm

SEPARATOR = "─" * 50

PI_BUSY = f"""
 --- find 3.10 anywhere ---

 Elapsed 96.0s

 ⠸ Working...

{SEPARATOR}
{SEPARATOR}
~/workspace/alice/project-a (master)
↑4.3M ↓21k 56.0%/200k (auto)                                       claude-opus-5-kiro
"""

PI_IDLE = f"""
 最漂亮的一点在这里：两个守恒方案接起来，还是守恒方案。
 要不要我用 Python 写个 10 行的 Sinkhorn？

{SEPARATOR}
{SEPARATOR}
~/workspace
↑488k ↓11k 27.7%/200k (auto)                                       claude-opus-5-kiro
"""

PI_IDLE_AFTER_COMPACTION = f"""
 Compacted from 203,325 tokens (ctrl+o to expand)

{SEPARATOR}
{SEPARATOR}
~/workspace/alice/project-b (master)
↑45M ↓333k R42M W28k CH0.0% ?/200k (auto)
"""

PI_BUSY_COMPACTING = f"""
 tool output here

 ⠴ Auto-compacting... (esc to cancel)

{SEPARATOR}
{SEPARATOR}
~/workspace
↑45M ↓333k ?/200k (auto)
"""

CODEX_BUSY = """
  Reading files under src/

  ◦ Working (7m 31s • esc to interrupt)

› Ask Codex to do anything

  gpt-5.5 default · ~/workspace/alice/project-c
"""

CODEX_IDLE = """
  - 输出 DataPackage URI 和目标量是多少？

─ Worked for 4m 34s ──────────────────────────────

› Ask Codex to do anything

  gpt-5.5 default · ~/workspace/alice/project-c
"""

CLAUDE_IDLE = """
  Done. The refactor is in place.

❯
  ? for shortcuts
"""

CLAUDE_BUSY = """
  Editing session_manager.py

✻ Reticulating splines…
"""

CLAUDE_WAITING = """
  Do you want to proceed?
  ❯ 1. Yes
    2. No
"""


def _capture(monkeypatch, content: str) -> None:
    def fake_run(args, **_kwargs):
        assert args[:2] == ["tmux", "capture-pane"]
        return SimpleNamespace(returncode=0, stdout=content)

    monkeypatch.setattr(sm.subprocess, "run", fake_run)


def test_pi_busy_spinner_is_not_idle(monkeypatch):
    _capture(monkeypatch, PI_BUSY)
    assert sm.check_tmux_idle("", "pi-dota") is False


def test_pi_prompt_footer_is_idle(monkeypatch):
    _capture(monkeypatch, PI_IDLE)
    assert sm.check_tmux_idle("", "goosip") is True


def test_pi_idle_right_after_compaction(monkeypatch):
    # The context gauge shows "?" until the next turn; that is still idle.
    _capture(monkeypatch, PI_IDLE_AFTER_COMPACTION)
    assert sm.check_tmux_idle("", "dc-pi") is True


def test_pi_compacting_is_busy(monkeypatch):
    _capture(monkeypatch, PI_BUSY_COMPACTING)
    assert sm.check_tmux_idle("", "dc-pi") is False


def test_codex_working_is_not_idle(monkeypatch):
    _capture(monkeypatch, CODEX_BUSY)
    assert sm.check_tmux_idle("", "RIO") is False


def test_codex_prompt_is_idle(monkeypatch):
    _capture(monkeypatch, CODEX_IDLE)
    assert sm.check_tmux_idle("", "RIO") is True


def test_claude_prompt_is_idle(monkeypatch):
    _capture(monkeypatch, CLAUDE_IDLE)
    assert sm.check_tmux_idle("", "moss-claude") is True


def test_claude_spinner_is_not_idle(monkeypatch):
    _capture(monkeypatch, CLAUDE_BUSY)
    assert sm.check_tmux_idle("", "moss-claude") is False


def test_claude_permission_prompt_is_not_idle(monkeypatch):
    # Waiting for input must not be reported as idle: it would fire a bogus
    # "task complete" notification while the agent is blocked.
    _capture(monkeypatch, CLAUDE_WAITING)
    assert sm.check_tmux_idle("", "moss-claude") is False
