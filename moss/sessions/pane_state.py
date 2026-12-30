"""Reading harness state (waiting, busy, idle, ready) from tmux pane text."""

import json
import os
import re
import subprocess
import threading
import time

from .claude_history import get_jsonl_path
from .claude_discovery import _find_session_tmux_pane


_TMUX_WAITING_CACHE_TTL = float(os.environ.get("MOSS_TMUX_WAITING_CACHE_TTL", "3"))
_TMUX_WAITING_CACHE_LOCK = threading.Lock()
_TMUX_WAITING_CACHE: dict[str, tuple[float, dict | None]] = {}
_TMUX_WAITING_REFRESHING: set[str] = set()


# ── Tmux pane waiting detection ──
_WAITING_PATTERNS = [
    (re.compile(r'Do you want to proceed\?'), 'permission', 'Tool permission required'),
    (re.compile(r'Would you like to proceed'), 'plan', 'Plan approval required'),
    (re.compile(r'Would you like to run the following command'), 'codex_permission', 'Codex wants to run a command'),
    (re.compile(r'Would you like to (?:make|create|edit|delete|write|apply)'), 'codex_permission', 'Codex wants to modify files'),
    (re.compile(r'❯\s+1\.\s+Yes'), 'choice', 'Waiting for your selection'),
    (re.compile(r'Enter to confirm.*Esc to cancel'), 'confirm', 'Waiting for confirmation'),
    (re.compile(r'Press enter to confirm or esc to cancel'), 'codex_permission', 'Codex awaiting confirmation'),
    # Codex startup update prompt ("Update available! X -> Y" -> "1. Update now" / "2. Skip")
    (re.compile(r'Update available![^\n]*\n[\s\S]{0,240}?(?:Update now|Skip)', re.I), 'choice', 'Codex 有可用更新，等待选择'),
    # Codex offers a newer model on startup (1. Try new model / 2. Use existing
    # model) and blocks the pane until one is picked.
    (re.compile(r'Try new model|Use existing model'), 'choice', 'Codex offers a newer model'),
    (re.compile(r'^[ \t]*(?:Choose the text style|Auto \(match terminal\)|Let\'s get started)', re.M | re.I), 'dialog', '启动初始化菜单，等待选择'),
    (re.compile(r'Bypass Permissions mode[\s\S]{0,300}?Yes,\s*I accept', re.I), 'dialog', '权限模式确认，等待选择'),
    (re.compile(r'press enter to confirm', re.I), 'confirm', 'Waiting for confirmation'),
    (re.compile(r'Is this a project you.*trust'), 'trust', 'Workspace trust prompt'),
    (re.compile(r'Do you trust.*the code in'), 'codex_trust', 'Codex workspace trust prompt'),
    (re.compile(r'Do you trust the contents of this directory'), 'trust', 'Workspace trust prompt'),
    (re.compile(r'Resume a previous conversation'), 'resume', 'Select a session to resume'),
    (re.compile(r'Enter to select.*↑/↓ to navigate'), 'choice', 'Waiting for your selection'),
    (re.compile(r'Which (?:model|option|session)'), 'choice', 'Waiting for your selection'),
    # Claude Code's one-time settings nudges ("Make auto mode your default
    # permission mode?" -> "Yes, set ..." / "No, keep ...") block the pane.
    (re.compile(r'❯\s+(?:Yes, set|No, keep)\b'), 'dialog', 'A Claude dialog is blocking the session'),
    # Hermes CLI / TUI dangerous-command approval, clarify questions, and action confirms.
    (re.compile(r'⚠️?\s*(?:Dangerous Command|Approval required|需要批准|需要授權)|(?:Allow once|仅允许一次|允許一次)[\s\S]{0,240}?(?:Allow (?:for )?this session|本次会话允许|本工作階段允許)|↑/↓\s*select\s*·\s*Enter\s*confirm.*Esc/Ctrl\+C\s*deny', re.I), 'permission', 'Hermes 请求命令执行权限'),
    (re.compile(r'needs your input[\s\S]{0,400}?↑/↓|↑/↓\s*(?:to\s+)?select,\s*Enter\s+to\s+lock,\s*Tab\s+next\s+question|\d+/\d+\s+answered\s*·\s*↑/↓|Tab/Shift\+Tab\s*(?:切换问题|切換問題|switch)', re.I), 'ask_question', 'Hermes 在问你问题'),
    (re.compile(r'type 1/2/3,\s*or\s*↑/↓\s*to\s*select,\s*Enter\s*to\s*confirm|Type 1/2/3 or use ↑/↓ then Enter', re.I), 'confirm', 'Hermes 等待确认'),
    (re.compile(r'↑/↓\s*to\s*select,\s*Enter\s*to\s*confirm', re.I), 'permission', 'Hermes 请求命令执行权限'),
    # Slash-command panels (/help, /model, /config, ...) take over the pane and
    # only close with a selection or Esc.
    (re.compile(r'Requesting permission for:[\s\S]{0,1200}?esc to cancel', re.I), 'panel', 'Antigravity 请求命令执行权限'),
    (re.compile(r'↑/↓ Navigate[\s\S]{0,200}?esc to cancel', re.I), 'panel', 'Antigravity 等待选择'),
    (re.compile(r'Esc to (?:cancel|exit|close|go back|clear)', re.I), 'panel', '打开了一个交互面板'),
    (re.compile(r'^\s*Keyboard:[\s\S]{0,240}?\besc (?:close|cancel|exit|go back|clear search)\b|^\s*Antigravity CLI\s+(?:general|commands|shortcuts)\b|^\s*↑/↓ Scroll.*\besc Close\b', re.M | re.I), 'panel', 'Antigravity 打开了一个交互面板'),
    # Codex's slash-command pickers (/model, /permissions, /theme, /resume …)
    # end with a lowercase key hint: "enter select · esc back", "esc exit".
    (re.compile(r'^\s*enter \w+.*·\s*esc (?:back|exit|cancel)\b|\besc exit\b', re.M), 'panel', 'Codex 打开了一个交互面板'),
    (re.compile(r'\?\s*$'), 'prompt', 'Claude is asking a question'),
]


def _extract_choices(content: str, truncate: bool = False) -> list[dict]:
    """Extract numbered/bulleted choices from terminal content.

    Supports:
    - Simple: "1. Option label"
    - Multi-select: "1. [✔] option_name\\n     Description"
    - Cursor: "❯" prefix marks current position
    """
    choices = []
    is_multiselect = "[✔]" in content or "[ ]" in content

    if is_multiselect:
        for m in re.finditer(r'(?:[❯▸]?\s*)?(\d+)\.\s+\[([ ✔✓xX])\]\s+(.+)', content):
            num = m.group(1)
            checked = m.group(2).strip() != ''
            label = re.sub(r'\s*[│║]\s*$', '', m.group(3)).strip()
            if label and len(label) < 200:
                choices.append({"num": num, "label": label, "checked": checked, "multiselect": True})
        submit = re.search(r'Submit', content)
        # Only trust a real menu: numbers must run 1..N. Otherwise these are
        # prose lines that merely start with "N." (e.g. an agent numbering its
        # steps), which would surface a bogus "Waiting for your selection".
        if not _numbered_menu_ok(choices):
            return []
        if submit:
            choices.append({"num": "submit", "label": "Submit", "checked": False, "is_submit": True, "multiselect": True})
    else:
        for m in re.finditer(r'^[ \t]*(?:[│║][ \t]*)?(?:[❯▸›>]\s*)?(\d+)\.\s+(.+)', content, re.M):
            num, label = m.group(1), re.sub(r'\s*[│║]\s*$', '', m.group(2)).strip()
            if truncate and len(label) >= 80:
                label = label[:77] + '…'
            if label and len(label) < 80:
                choices.append({"num": num, "label": label})
        if not _numbered_menu_ok(choices):
            return []

    return choices[-10:]


def _numbered_menu_ok(choices: list[dict]) -> bool:
    """True only when the numbered items look like a real 1..N selection menu.

    Guards against prose that merely starts with "N." (an agent numbering its
    reasoning steps, a changelog, etc.) being misread as menu options. A genuine
    TUI menu enumerates contiguously from 1.
    """
    nums = []
    for c in choices:
        n = c.get("num", "")
        if isinstance(n, str) and n.isdigit():
            nums.append(int(n))
    if not nums:
        return False
    return min(nums) == 1 and set(nums) == set(range(1, max(nums) + 1))


def check_pending_ask_question(session_id: str, cwd: str) -> dict | None:
    """Check if the session has an unanswered AskUserQuestion by scanning JSONL tail."""
    jsonl_path = get_jsonl_path(session_id, cwd)
    if not jsonl_path:
        return None

    last_ask = None
    last_ask_idx = -1
    answered_tool_ids: set[str] = set()
    last_activity_idx = -1  # index of last assistant text / user message

    try:
        with open(jsonl_path) as f:
            # Read only the last 200 lines for performance
            lines = f.readlines()
            tail = lines[-200:]
            for idx, raw in enumerate(tail):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                msg_type = obj.get("type")
                if msg_type == "assistant":
                    content = obj.get("message", {}).get("content", [])
                    if isinstance(content, list):
                        for item in content:
                            if (item.get("type") == "tool_use"
                                    and item.get("name") == "AskUserQuestion"):
                                questions = item.get("input", {}).get("questions", [])
                                if questions:
                                    last_ask = {"id": item.get("id"), "questions": questions}
                                    last_ask_idx = idx
                            elif item.get("type") == "text" and item.get("text", "").strip():
                                last_activity_idx = idx  # Claude said something
                elif msg_type == "user":
                    content = obj.get("message", {}).get("content")
                    if isinstance(content, list):
                        for item in content:
                            if item.get("type") == "tool_result":
                                answered_tool_ids.add(item.get("tool_use_id"))
                            elif item.get("type") == "text" or isinstance(item, str):
                                last_activity_idx = idx  # user sent a message
                    elif isinstance(content, str) and content.strip():
                        last_activity_idx = idx
    except OSError:
        return None

    # Pending only if: unanswered AND no later activity (declined/moved-on questions
    # have assistant text or user messages after the tool_use but no tool_result)
    if (last_ask and last_ask["id"] not in answered_tool_ids
            and last_activity_idx <= last_ask_idx):
        return last_ask
    return None


def cached_tmux_waiting(pane: str | None) -> dict | None:
    """Read the latest waiting state without subprocesses or background work."""
    if not pane:
        return None
    with _TMUX_WAITING_CACHE_LOCK:
        cached = _TMUX_WAITING_CACHE.get(pane)
        return dict(cached[1]) if cached and cached[1] else None


_AGY_DIALOG_RE = re.compile(
    r'Requesting permission for:|Run this command\?|↑/↓ Navigate|'
    r'^\s*Keyboard:[\s\S]{0,240}?\besc (?:close|cancel|exit|go back|clear search)\b|'
    r'^\s*Antigravity CLI\s+(?:general|commands|shortcuts)\b|'
    r'^\s*↑/↓ Scroll.*\besc Close\b',
    re.M | re.I,
)
_AGY_MAIN_COMPOSER_RE = re.compile(r'^[─━]{20,}\s*\n>(?:[^\n]*\n){1,10}[─━]{20,}', re.M)
_AGY_RUNNING_PROMPT_RE = re.compile(r'^[─━]{20,}\s*\n>(?:[^\n]*\n){1,10}[─━]{20,}\s*\n\s*esc to cancel\b', re.M | re.I)


def _is_agy_running_footer(content: str) -> bool:
    """True when the bottom of the pane is Antigravity's main composer (idle, busy, or autocomplete), not a modal dialog."""
    if not content:
        return False
    tail_lines = [line for line in content.rstrip().splitlines()][-14:]
    tail = '\n'.join(tail_lines)
    # Whenever AGY's main composer box (`───\n> ...\n───`) is rendered at the bottom
    # of the pane (idle `? for shortcuts`, busy `esc to cancel`, or slash autocomplete
    # `No matches / ↑/↓ Navigate · enter Select · tab Complete`), no blocking modal is open.
    composers = list(_AGY_MAIN_COMPOSER_RE.finditer(tail))
    composer = composers[-1] if composers else None
    if composer and not re.search(r'Requesting permission for:|Run this command\?', tail[composer.end():], re.I):
        return True
    if 'esc to cancel' not in tail.lower():
        return False
    if _AGY_DIALOG_RE.search(tail):
        return False
    if re.search(r'^\s*[>❯›]\s+\d+\.\s', tail, re.M):
        return False
    return bool(re.search(r'^\s*esc to cancel\s+\S.*·\s*\S', tail, re.M | re.I))


def _agy_idle_composer_offset(text: str) -> int:
    """Offset of AGY's bottom composer box when AGY is visibly at its idle prompt (`? for shortcuts`)."""
    composers = list(_AGY_MAIN_COMPOSER_RE.finditer(text))
    if not composers:
        return -1
    last = composers[-1]
    after = text[last.end():]
    if re.search(r'^\s*esc to cancel\b', after, re.M | re.I):
        return -1
    if '? for shortcuts' in after:
        return last.start()
    return -1


_ANSI_CSI_RE = re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')

_STARTUP_BLOCK_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r'Update available![^\n]*\n[\s\S]{0,240}?(?:Update now|Skip)|new version available[\s\S]{0,180}?Skip', re.I), '终端正在询问是否更新'),
    (re.compile(r'Do you trust|Is this a project you.*trust|trust the files in this folder|Yes,\s*I trust', re.I), '终端正在等待目录信任确认'),
    (re.compile(r'Try new model|Use existing model', re.I), '终端正在等待选择模型'),
    (re.compile(r'Choose the text style|Auto \(match terminal\)|Select theme|Let\'s get started', re.I), '终端正在显示初始化设置'),
    (re.compile(r'Bypass Permissions mode[\s\S]{0,300}?Yes,\s*I accept', re.I), '终端正在等待权限模式确认'),
    (re.compile(r'[❯›]\s*(?:Yes,\s*set|No,\s*keep)\b', re.I), '终端正在等待设置确认'),
    (re.compile(r'Select login method|Sign in with|Log in to|Paste (?:the )?(?:authorization )?code|Enter your API key|Authentication required', re.I), '终端正在等待登录认证'),
    (re.compile(r'Press enter to (?:continue|confirm)|Enter to confirm.*Esc to cancel|Enter to select.*↑/↓ to navigate|↑/↓ to navigate.*Enter to (?:confirm|select)', re.I), '终端正在等待交互确认'),
    (re.compile(r'Would you like to proceed|Do you want to proceed\?|Would you like to run the following command|Would you like to (?:make|create|edit|delete|write|apply)', re.I), '终端正在等待操作确认'),
    (re.compile(r'^[ \t]*[❯›>]\s*1\.\s+\S[^\n]*\n(?:[ \t]*[^\n]*\n){0,4}[ \t]*2\.\s+\S', re.M), '终端正在等待菜单选择'),
]


def _last_bare_idle_prompt_offset(text: str) -> int:
    """Offset of the last bare idle `❯` composer line, ignoring choice cursors and modal prompts."""
    last_prompt = -1
    for pm in re.finditer(r'^[ \t]*❯(?:[ \t]+(.*))?$', text, re.M):
        after = (pm.group(1) or '').strip()
        if re.match(r'^\d+\.\s', after) or re.match(r'^(?:Yes,\s*(?:set|I\b)|No,\s*(?:keep|exit|cancel|thanks))\b', after, re.I):
            continue
        last_prompt = pm.start()
    return last_prompt


def _last_codex_idle_prompt_offset(text: str) -> int:
    """Offset of the last Codex main composer line (`› ...`), ignoring numbered menu items like `› 1. Update now`."""
    last_prompt = -1
    for pm in re.finditer(r'^[ \t]*›(?:[ \t]+(.*))?$', text, re.M):
        after = (pm.group(1) or '').strip()
        if re.match(r'^\d+\.\s', after) or re.match(r'^(?:Yes\b|No\b|Update\b|Skip\b|Try new model\b|Use existing model\b)', after, re.I):
            continue
        last_prompt = pm.start()
    return last_prompt


def inspect_auto_chat_readiness(content: str, harness: str) -> dict:
    """Decide whether a shell-started agent pane is ready to auto-switch into Chat view.

    Returns ``{"ready": bool, "blocked": bool, "reason": str}``.
    When a blocking startup/interactive prompt (e.g. Codex "Update available!",
    workspace trust, model upgrade, Claude theme/trust/login prompt) is visible
    on screen—or when Codex/Claude is still booting and has not yet rendered its
    main composer—keep the user in the terminal pane instead of yanking them
    into Chat view.
    """
    clean = _ANSI_CSI_RE.sub('', content or '').rstrip()
    tail = '\n'.join(clean.splitlines()[-35:])
    kind = (harness or '').strip().lower()

    if kind == 'claude':
        last_composer = _last_bare_idle_prompt_offset(tail)
    elif kind == 'codex':
        last_composer = _last_codex_idle_prompt_offset(tail)
    elif kind == 'agy':
        last_composer = len(tail) if _is_agy_running_footer(tail) else -1
    else:
        last_composer = -1

    for pattern, reason in _STARTUP_BLOCK_PATTERNS:
        match = pattern.search(tail)
        if not match:
            continue
        if last_composer >= 0 and match.start() < last_composer:
            continue
        return {'ready': False, 'blocked': True, 'reason': reason}

    if kind == 'codex':
        codex_ready = (
            last_composer >= 0
            or bool(_CODEX_BUSY_PATTERN.search(tail))
            or bool(re.search(r'\?\s+for shortcuts|\bcontext left\b', tail, re.I))
        )
        if not codex_ready:
            return {'ready': False, 'blocked': True, 'reason': '正在等待 Codex 启动就绪'}
    elif kind == 'claude':
        claude_ready = (
            last_composer >= 0
            or bool(_CLAUDE_BUSY_PATTERN.search(tail))
            or bool(re.search(r'\?\s+for shortcuts|shift\+tab to cycle', tail, re.I))
        )
        if not claude_ready:
            return {'ready': False, 'blocked': True, 'reason': '正在等待 Claude Code 启动就绪'}

    return {'ready': True, 'blocked': False, 'reason': ''}


def check_tmux_pane_auto_chat_ready(pane_target: str | None, harness: str) -> dict:
    """Capture the tail of one tmux pane and check whether auto-switching to Chat is safe."""
    if not pane_target:
        return {'ready': True, 'blocked': False, 'reason': ''}
    try:
        result = subprocess.run(
            ['tmux', 'capture-pane', '-t', pane_target, '-p', '-S', '-35'],
            capture_output=True, text=True, timeout=2,
        )
        if result.returncode != 0:
            return {'ready': True, 'blocked': False, 'reason': ''}
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return {'ready': True, 'blocked': False, 'reason': ''}
    return inspect_auto_chat_readiness(result.stdout or '', harness)


def _agy_main_composer_offset(text: str) -> int:
    """Offset of the last AGY main composer box when it is visible without a trailing permission modal."""
    if not _is_agy_running_footer(text):
        return -1
    matches = list(_AGY_MAIN_COMPOSER_RE.finditer(text))
    if matches:
        return matches[-1].start()
    return len(text)


def _detect_tmux_waiting(content: str) -> dict | None:
    """Analyze captured tmux pane text and return waiting metadata if an active prompt is blocking."""
    agy_main_composer = _is_agy_running_footer(content)
    panel_tail = '\n'.join(content.rstrip().splitlines()[-16:])
    for pattern, kind, message in _WAITING_PATTERNS:
        target_text = panel_tail if kind == 'panel' else content
        match = pattern.search(target_text)
        if not match:
            continue
        if kind == 'panel' and agy_main_composer:
            continue
        last_prompt = max(
            _last_bare_idle_prompt_offset(target_text),
            _last_codex_idle_prompt_offset(target_text),
            _agy_main_composer_offset(target_text),
        )
        if last_prompt >= 0 and match.start() < last_prompt:
            continue
        lines = [line for line in target_text.strip().split('\n') if line.strip()]
        candidate = {
            'waiting': True,
            'kind': kind,
            'message': message,
            'context': '\n'.join(lines[-8:]),
        }
        if kind == 'panel' and message in ('Antigravity 请求命令执行权限', 'Antigravity 等待选择'):
            candidate['alert'] = True
        if kind in ('choice', 'resume', 'codex_permission', 'codex_trust', 'panel', 'permission', 'ask_question'):
            choices = _extract_choices(target_text, truncate=(kind == 'panel'))
            if choices:
                candidate['choices'] = choices
            elif kind == 'choice':
                continue
        return candidate
    return None


def _refresh_tmux_waiting(pane: str) -> None:
    """Populate one pane's waiting state outside latency-sensitive requests."""
    waiting: dict | None = None
    try:
        try:
            result = subprocess.run(
                ["tmux", "capture-pane", "-t", pane, "-p", "-S", "-15"],
                capture_output=True, text=True, timeout=3,
            )
            content = result.stdout if result.returncode == 0 else ""
        except (subprocess.TimeoutExpired, FileNotFoundError):
            content = ""

        waiting = _detect_tmux_waiting(content)
    finally:
        with _TMUX_WAITING_CACHE_LOCK:
            _TMUX_WAITING_CACHE[pane] = (time.monotonic(), waiting)
            _TMUX_WAITING_REFRESHING.discard(pane)


def check_tmux_waiting(session_id: str, tmux_target: str | None = None) -> dict | None:
    """Return cached waiting state and refresh it asynchronously.

    ``subprocess.run(timeout=...)`` cannot bound time spent in fork/exec itself
    on a process-saturated shared host, so HTTP polling must never synchronously
    launch ``tmux capture-pane``.
    """
    pane = tmux_target
    if not pane:
        pane, _ = _find_session_tmux_pane(session_id)
    if not pane:
        return None

    now = time.monotonic()
    with _TMUX_WAITING_CACHE_LOCK:
        cached = _TMUX_WAITING_CACHE.get(pane)
        stale = not cached or now - cached[0] >= _TMUX_WAITING_CACHE_TTL
        if stale and pane not in _TMUX_WAITING_REFRESHING:
            _TMUX_WAITING_REFRESHING.add(pane)
            threading.Thread(
                target=_refresh_tmux_waiting,
                args=(pane,),
                name="moss-tmux-waiting",
                daemon=True,
            ).start()
        return dict(cached[1]) if cached and cached[1] else None


# Pi/dell-pi TUI: braille spinner + status label while a turn, compaction,
# retry or branch summary is in flight.
_PI_BUSY_PATTERN = re.compile(
    r'[\u2800-\u28ff]\s*\S*\s*'
    r'(?:Working|Compacting|Auto-compacting|Context overflow|Retrying|Summarizing|Thinking)'
)
# Pi's idle footer always carries the context gauge, e.g.
# "↑100M ↓301k 82.3%/200k (auto)"; the percentage shows "?" right after a compaction.
_PI_IDLE_FOOTER_PATTERN = re.compile(r'(?:[\d.]+%|\?)/\d+[kKmM]')
# Codex TUI: "Working (1m 2s • esc to interrupt)" while a foreground turn runs,
# "› Ask Codex …" at the idle prompt. Note: "N background terminal(s) running"
# stays on screen while the foreground prompt is idle; background liveness is
# tracked via session_background_activity rather than locking foreground input.
_CODEX_BUSY_PATTERN = re.compile(
    r'Working \(|Waiting for background terminal|esc to interrupt',
    re.I,
)
_CODEX_IDLE_PROMPT_PATTERN = re.compile(r'^\s*[›>]\s+\S', re.M)
# Claude Code 2.1.x: cycles across all 6 star/dot spinner frames (`·`, `✢`, `✳`,
# `✶`, `✻`, `✽`, or `*`) on a status row ending with `…` (while past-tense summary
# rows say `✻ Worked for 1m · done ...` without a trailing active ellipsis), plus
# `(esc to interrupt)` / `Compacting conversation`.
_CLAUDE_BUSY_PATTERN = re.compile(
    r'^\s*(?:[✢✳✶✻✽\*]|·)\s+(?!.*·\s*done\b)\S[^\n]*…|'
    r'(?:esc|ctrl\+c)\s+to\s+interrupt|'
    r'\bCompacting(?:\s+conversation)?…',
    re.M | re.I,
)


# Antigravity CLI (agy): shows `esc to cancel` in the footer or a braille
# spinner / active `○ Running (` line while busy. Do NOT match past-tense
# `○ Thought for ...` rows because they stay permanently in chat output after
# the turn finishes.
_AGY_BUSY_PATTERN = re.compile(
    r'^\s*esc to cancel\b|[\u2800-\u28ff]\s+(?:Running|Thinking|Searching|Reading|Editing|Writing|Working|Generating|Analyzing|Planning|Waiting|Calling)|^\s*○\s+Running\s*\(',
    re.M | re.I,
)
# Hermes CLI/TUI:
# - classic prompt_toolkit CLI renders `☤ ❯` (agent working) or `<spinner> ❯` (command running),
#   plus `msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel`, `command in progress ·`,
#   `Processing command...`, `⚡ Interrupting agent...`, or legacy `enter interrupt · tab queue`;
# - Ink ui-tui renders `Ctrl+C to interrupt…` / `Ctrl+C 中断…`, braille spinner + elapsed clock
#   (`⠋  · 12s`), or `─ <face> <verb>… · 12s │ <model>` in StatusRule.
_HERMES_BUSY_PATTERN = re.compile(
    r'^[ \t]*☤[ \t]+(?:\S+[ \t]+)?[❯>$#›»→]|'
    r'msg=interrupt\s*·\s*/queue|'
    r'enter interrupt\s*·\s*tab queue|'
    r'Ctrl\+C\s+(?:to\s+interrupt|cancel|中断|取消)|'
    r'command in progress\s*·|Processing command\.{0,3}|'
    r'interrupting\b|'
    r'[\u2800-\u28ff].*(?:processing|thinking|compressing|working|running|delegating|·\s*\d+\s*[hms])|'
    r'^─\s+.*…\s+·\s+\d+(?:[hms]|\s)+\s*│|'
    r'Compressing \d+ messages',
    re.M | re.I,
)
_HERMES_MODAL_PROMPT_RE = re.compile(r'^[ \t]*[⚠?✎🔐🔑⚙][ \t]+(?:\S+[ \t]+)?[❯>$#›»→]', re.M)
_ACTIVE_SPINNER_RE = re.compile(r'[✻✽\*✶].*…')


def is_tmux_pane_explicitly_busy(tmux_target: str | None) -> bool:
    """Return True only when the pane visibly displays an active busy spinner/footer."""
    if not tmux_target:
        return False
    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", tmux_target, "-p", "-S", "-12"],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode != 0 or not result.stdout:
            return False
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    lines = [l for l in result.stdout.strip().split('\n') if l.strip()]
    if not lines:
        return False
    tail = '\n'.join(lines[-6:])
    wide_tail = '\n'.join(lines[-10:])
    # If AGY's idle composer (`───\n> ...\n───\n? for shortcuts`) is at the bottom,
    # any busy-looking phrases above it are finished chat prose, not a live turn.
    agy_idle_at = _agy_idle_composer_offset(wide_tail)
    if agy_idle_at >= 0:
        return False
    return bool(
        _PI_BUSY_PATTERN.search(wide_tail)
        or _CODEX_BUSY_PATTERN.search(wide_tail)
        or _CLAUDE_BUSY_PATTERN.search(wide_tail)
        or _AGY_BUSY_PATTERN.search(wide_tail)
        or _HERMES_BUSY_PATTERN.search(wide_tail)
        or _ACTIVE_SPINNER_RE.search(tail)
    )


def check_tmux_idle(session_id: str, tmux_target: str | None = None) -> bool:
    """Check whether the agent in a tmux pane is idle (at its input prompt).

    Covers every TUI harness MOSS drives, not only Claude: the global activity
    monitor derives session.completed events (notifications, TTS, finish guard)
    from this function, so a Claude-only heuristic leaves pi/codex/hermes sessions
    permanently "busy" and they never report completion.
    """
    pane = tmux_target
    if not pane:
        pane, _ = _find_session_tmux_pane(session_id)
    if not pane:
        return False

    try:
        result = subprocess.run(
            ["tmux", "capture-pane", "-t", pane, "-p", "-S", "-12"],
            capture_output=True, text=True, timeout=3,
        )
        if result.returncode != 0:
            return False
        content = result.stdout
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False

    lines = [l for l in content.strip().split('\n') if l.strip()]
    if not lines:
        return False
    tail = '\n'.join(lines[-6:])
    # Pi/Codex/Claude draw their status line above the separator + footer block,
    # so the busy marker can sit several lines above the bottom edge.
    wide_tail = '\n'.join(lines[-10:])

    # If AGY's idle composer (`───\n> ...\n───\n? for shortcuts`) is visibly at
    # the bottom, check only what appears AFTER it so finished replies mentioning
    # `esc to cancel` / `Working (` / `Enter to confirm` never keep AGY busy.
    agy_idle_at = _agy_idle_composer_offset(wide_tail)
    busy_scope = wide_tail[agy_idle_at:] if agy_idle_at >= 0 else wide_tail

    if (_PI_BUSY_PATTERN.search(busy_scope)
            or _CODEX_BUSY_PATTERN.search(busy_scope)
            or _CLAUDE_BUSY_PATTERN.search(busy_scope)
            or _AGY_BUSY_PATTERN.search(busy_scope)
            or _HERMES_BUSY_PATTERN.search(busy_scope)):
        return False

    # Active spinner = model/tool actively working (ends with "…")
    # Past-tense ("Worked for", "Brewed for") is NOT busy.
    if agy_idle_at < 0 and _ACTIVE_SPINNER_RE.search(tail):
        return False
    idle_footer = ('? for shortcuts' in tail
                   or '/ commands · @ files · ! shell' in wide_tail
                   or 'to hide tasks' in tail
                   or 'to show tasks' in tail
                   or '← for agents' in tail
                   or '↓ to manage' in tail
                   or 'new task?' in tail
                   or '100% context used' in tail
                   or bool(_PI_IDLE_FOOTER_PATTERN.search(wide_tail))
                   or bool(_CODEX_IDLE_PROMPT_PATTERN.search(wide_tail)))
    if re.search(r'❯', tail) or idle_footer:
        if _HERMES_MODAL_PROMPT_RE.search(busy_scope):
            return False
        agy_footer = _is_agy_running_footer(wide_tail)
        for pattern, kind, message in _WAITING_PATTERNS:
            if kind == 'panel' and agy_footer:
                continue
            target_chunk = wide_tail if kind != 'prompt' else tail
            m = pattern.search(target_chunk)
            if m:
                last_prompt = max(
                    _last_bare_idle_prompt_offset(target_chunk),
                    _last_codex_idle_prompt_offset(target_chunk),
                    _agy_main_composer_offset(target_chunk),
                )
                if last_prompt < 0 or m.start() >= last_prompt:
                    return False  # Waiting for input, not idle
        return True
    return False


def _drop_waiting_cache(pane: str) -> None:
    """Input just went to this pane: a cached dialog is stale from now on."""
    with _TMUX_WAITING_CACHE_LOCK:
        _TMUX_WAITING_CACHE.pop(pane, None)
