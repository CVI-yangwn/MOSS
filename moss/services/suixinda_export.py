"""Export a session turn-range as a SuiXinDa (随心搭) replay component.

The flow the user asked for:

* Pick an agent session and a turn range (reuses the existing export path).
* Redact obvious secrets (API keys / bearer tokens) from the text.
* Normalise the three harness message shapes (pi's string assistant, claude/
  codex ``parts`` with ``tool_use``, standalone ``tool_result`` messages) into a
  flat ``turns[]`` structure a replay UI can render.
* Upload only the *data JSON* to a public BOS bucket and take its HTTPS URL —
  the component reads it at runtime via ``Ku.proxy.get`` (SuiXinDa forbids
  inlining data).
* Generate the ``.SuiXinDa.js`` component with that URL baked in and write it to
  a *local* file. The .js itself is never uploaded: uploading it to the public
  link mangles the Chinese text, and the user drops the file into SuiXinDa by
  hand anyway.

Summary mode is a future improvement; this is the raw replay.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any

# --- secret redaction --------------------------------------------------------
# Conservative: match well-known key/token shapes, not arbitrary long strings,
# so we do not shred normal prose or file paths.
_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"AKIA[0-9A-Z]{12,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{6,}"),  # JWT
    # key/token/secret/password: "value" or =value
    re.compile(
        r"(?i)\b(api[_-]?key|access[_-]?key|secret[_-]?key|secret|token|bearer|password|passwd)\b"
        r"\s*[=:]\s*[\"']?([A-Za-z0-9_\-\.]{6,})[\"']?"
    ),
]

_REDACTED = "[REDACTED]"


def redact_secrets(text: str) -> str:
    if not text:
        return text
    out = text
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 2:
            out = pattern.sub(lambda m: m.group(0).replace(m.group(2), _REDACTED), out)
        else:
            out = pattern.sub(_REDACTED, out)
    return out


# --- message normalisation ---------------------------------------------------

def _clip(text: str, limit: int = 160) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def _part_text(part: Any) -> str:
    if isinstance(part, str):
        return part
    if isinstance(part, dict):
        return str(part.get("text") or "")
    return ""


def _tool_input(part: dict) -> str:
    for key in ("inputSummary", "input", "arguments", "args"):
        value = part.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            return value
        try:
            return json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(value)
    return ""


def normalize_turns(messages: list[dict]) -> list[dict]:
    """Group a flat message list into turns keyed on user messages.

    Each turn: ``{index, user, userTime, steps[]}`` where a step is either
    ``{kind:"text", text}`` or ``{kind:"tool", name, input, result}``. Tool
    results are paired back to their ``tool_use`` by ``toolUseId``; an orphan
    result (no matching call in range) becomes its own tool step.
    """
    turns: list[dict] = []
    current: dict | None = None
    # tool_use id -> the step dict awaiting its result
    pending_tools: dict[str, dict] = {}

    def ensure_turn(user_text: str = "", ts: Any = None) -> dict:
        turn = {"index": len(turns) + 1, "user": user_text, "userTime": ts, "steps": []}
        turns.append(turn)
        return turn

    for msg in messages:
        role = str(msg.get("role") or "")
        ts = msg.get("timestamp")
        if role == "user":
            current = ensure_turn(redact_secrets(str(msg.get("content") or "")), ts)
            pending_tools = {}
            continue

        if current is None:
            # assistant/tool before any user (e.g. a resumed range): open a turn.
            current = ensure_turn("", ts)

        if role == "assistant":
            content = msg.get("content")
            parts = msg.get("parts")
            if isinstance(content, str) and content and not parts:
                current["steps"].append({"kind": "text", "text": redact_secrets(content)})
            for part in parts or []:
                ptype = part.get("type") if isinstance(part, dict) else None
                if ptype == "tool_use" or (isinstance(part, dict) and part.get("name")):
                    step = {
                        "kind": "tool",
                        "name": str(part.get("name") or "tool"),
                        "input": redact_secrets(_tool_input(part)),
                        "result": "",
                    }
                    current["steps"].append(step)
                    tool_id = str(part.get("id") or "")
                    if tool_id:
                        pending_tools[tool_id] = step
                else:
                    text = redact_secrets(_part_text(part))
                    if text:
                        current["steps"].append({"kind": "text", "text": text})
        elif role in ("tool_result", "tool"):
            result_text = redact_secrets(str(msg.get("content") or ""))
            tool_id = str(msg.get("toolUseId") or msg.get("tool_use_id") or "")
            step = pending_tools.get(tool_id)
            if step is not None:
                step["result"] = result_text
            else:
                current["steps"].append(
                    {"kind": "tool", "name": "tool_result", "input": "", "result": result_text}
                )
        elif role in ("system", "system_error"):
            text = redact_secrets(str(msg.get("content") or _part_text(msg)))
            if text:
                current["steps"].append({"kind": "system", "text": text})

    return turns


def build_replay_data(meta: dict, messages: list[dict], turn_range: dict | None) -> dict:
    return {
        "title": meta.get("title") or meta.get("tmuxSession") or meta.get("sessionId") or "session",
        "harness": meta.get("harness") or "",
        "cwd": meta.get("cwd") or "",
        "turnRange": turn_range,
        "exportedAt": int(time.time() * 1000),
        "turns": normalize_turns(messages),
    }


# --- BOS upload --------------------------------------------------------------

_DEFAULT_BUCKET_PREFIX = os.environ.get("MOSS_SUIXINDA_BOS_PREFIX", "").rstrip("/")
_HTTP_PREFIX = os.environ.get("MOSS_SUIXINDA_HTTP_PREFIX", "").rstrip("/")


_REPO_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _bcecmd() -> str:
    # Prefer env override, repo-local or ~/.moss/bin copy, then PATH / system install.
    if os.environ.get("BCECMD"):
        return os.environ["BCECMD"]
    repo_bcecmd = os.path.join(_REPO_DIR, "bin", "bcecmd")
    if os.path.exists(repo_bcecmd):
        return repo_bcecmd
    moss_bcecmd = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "bin", "bcecmd")
    if os.path.exists(moss_bcecmd):
        return moss_bcecmd
    import shutil
    return shutil.which("bcecmd") or "/usr/local/bin/bcecmd"


# The pdc_env STS tokens on this host are read-only for the share bucket. The
# writable credential is checked into config/bos_config (see .gitignore -f add).
# Override with MOSS_SUIXINDA_BOS_CONF for a different deployment.
_DEFAULT_BOS_CONF = os.path.join(_REPO_DIR, "config", "bos_config")


def _bos_conf_path() -> str:
    return os.environ.get("MOSS_SUIXINDA_BOS_CONF", _DEFAULT_BOS_CONF)


def upload_data_json(local_path: str, remote_name: str) -> dict:
    """Upload the data JSON to the public bucket; return {success, url}."""
    bos_uri = f"{_DEFAULT_BUCKET_PREFIX}/{remote_name}"
    http_url = f"{_HTTP_PREFIX}/{remote_name}"
    # bcecmd signs per-bucket region; a proxy in the env corrupts the signature,
    # so strip proxy vars for the child process.
    env = {k: v for k, v in os.environ.items()
           if k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}}
    cmd = [_bcecmd()]
    conf = _bos_conf_path()
    if conf and os.path.isdir(conf):
        cmd += ["--conf-path", conf]
    cmd += ["bos", "cp", local_path, bos_uri]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, env=env)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"bcecmd failed: {exc}"}
    combined = f"{proc.stdout}\n{proc.stderr}"
    # bcecmd exits 0 even on some failures and prints "[0] objects upload failed"
    # in the same summary line as success, so match the positive marker rather
    # than a "failed" substring.
    uploaded_ok = re.search(r"\[[1-9]\d*\] objects? uploaded", combined)
    if proc.returncode != 0 or "AccessDenied" in combined or not uploaded_ok:
        detail = next((ln.strip() for ln in combined.splitlines()
                       if "error" in ln.lower() or "denied" in ln.lower()), "")
        return {"success": False, "error": detail or (proc.stderr or proc.stdout or "upload failed").strip()}
    return {"success": True, "url": http_url, "bos": bos_uri}


# --- component generation ----------------------------------------------------

def _js_string(value: str) -> str:
    """Embed a Python string as a JS single-quoted literal."""
    return json.dumps(value, ensure_ascii=False)


def render_component(data_url: str, component_name: str = "SessionReplay") -> str:
    """The SuiXinDa .js replay component. Data is fetched from data_url."""
    return _COMPONENT_TEMPLATE.replace("__DATA_URL__", _js_string(data_url)).replace(
        "__COMPONENT_NAME__", component_name
    )


# Template kept as a module constant so tests can assert on it without a network
# round-trip. Uses global React (no imports), CSS via useEffect, Ku.proxy.get.
_COMPONENT_TEMPLATE = r"""export default function __COMPONENT_NAME__() {
  var R = React;
  var useState = R.useState, useEffect = R.useEffect, useMemo = R.useMemo;
  var h = R.createElement;
  var DATA_URL = __DATA_URL__;

  var _d = useState(null); var data = _d[0]; var setData = _d[1];
  var _e = useState(''); var err = _e[0]; var setErr = _e[1];
  var _o = useState({}); var open = _o[0]; var setOpen = _o[1];

  useEffect(function () {
    Ku.proxy.get({ url: DATA_URL }).then(function (raw) {
      var parsed;
      if (typeof raw === 'string') parsed = JSON.parse(raw);
      else if (raw instanceof ArrayBuffer || ArrayBuffer.isView(raw))
        parsed = JSON.parse(new TextDecoder().decode(raw));
      else parsed = raw;
      setData(parsed);
      var o = {}; (parsed.turns || []).forEach(function (t) { o[t.index] = true; });
      setOpen(o);
    }).catch(function (e) { setErr(String(e && e.message || e)); });
  }, []);

  useEffect(function () {
    var id = 'sxd-replay-style';
    if (document.getElementById(id)) return;
    var el = document.createElement('style');
    el.id = id;
    el.textContent = __STYLE__;
    document.head.appendChild(el);
    return function () { var e = document.getElementById(id); if (e) e.remove(); };
  }, []);

  var turns = useMemo(function () { return (data && data.turns) || []; }, [data]);

  function toggle(i) { setOpen(function (o) { var n = {}; for (var k in o) n[k] = o[k]; n[i] = !o[i]; return n; }); }

  if (err) return h('div', { className: 'sxd-wrap' }, h('div', { className: 'sxd-err' }, 'Load failed: ' + err));
  if (!data) return h('div', { className: 'sxd-wrap' }, h('div', { className: 'sxd-empty' }, 'Loading…'));

  var head = h('div', { key: 'hd', className: 'sxd-hd' }, [
    h('h1', { key: 't' }, data.title || 'Session Replay'),
    h('p', { key: 's' }, [
      data.harness ? h('span', { key: 'h', className: 'sxd-tag' }, data.harness) : null,
      data.cwd ? h('span', { key: 'c', className: 'sxd-cwd' }, data.cwd) : null,
      h('span', { key: 'n', className: 'sxd-cwd' }, turns.length + ' turns'),
    ]),
  ]);

  function renderStep(step, k) {
    if (step.kind === 'tool') {
      return h('div', { key: k, className: 'sxd-tool' }, [
        h('div', { key: 'n', className: 'sxd-tool-name' }, '⚙ ' + step.name),
        step.input ? h('pre', { key: 'i', className: 'sxd-tool-in' }, step.input) : null,
        step.result ? h('pre', { key: 'r', className: 'sxd-tool-out' }, step.result) : null,
      ]);
    }
    if (step.kind === 'system') {
      return h('div', { key: k, className: 'sxd-sys' }, step.text);
    }
    return h('div', { key: k, className: 'sxd-asst' }, step.text);
  }

  var body = turns.map(function (turn) {
    var isOpen = !!open[turn.index];
    return h('div', { key: turn.index, className: 'sxd-turn' }, [
      h('div', { key: 'u', className: 'sxd-user', onClick: function () { toggle(turn.index); } }, [
        h('span', { key: 'i', className: 'sxd-turn-idx' }, '#' + turn.index),
        h('span', { key: 'x', className: 'sxd-user-text' }, turn.user || '(no prompt)'),
        h('span', { key: 'c', className: 'sxd-caret' }, isOpen ? '▾' : '▸'),
      ]),
      isOpen ? h('div', { key: 's', className: 'sxd-steps' },
        (turn.steps || []).map(function (step, i) { return renderStep(step, i); })) : null,
    ]);
  });

  return h('div', { className: 'sxd-wrap' }, [head, h('div', { key: 'b', className: 'sxd-body' }, body)]);
}
"""

_STYLE = (
    ".sxd-wrap{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
    "background:#f8f9fc;padding:24px;min-height:100vh;color:#1a1a2e}"
    ".sxd-hd{background:#fff;border:1px solid #e2e5f1;border-radius:12px;padding:18px 24px;margin-bottom:18px}"
    ".sxd-hd h1{margin:0;font-size:19px}"
    ".sxd-hd p{margin:6px 0 0;font-size:12px;color:#888;display:flex;gap:8px;align-items:center;flex-wrap:wrap}"
    ".sxd-tag{background:#eef0fb;color:#5b6af0;border-radius:5px;padding:2px 8px;font-weight:600}"
    ".sxd-cwd{color:#999}"
    ".sxd-turn{background:#fff;border:1px solid #e2e5f1;border-radius:10px;margin-bottom:10px;overflow:hidden}"
    ".sxd-user{display:flex;gap:10px;align-items:flex-start;padding:12px 16px;cursor:pointer;background:#fbfcff}"
    ".sxd-user:hover{background:#f2f4fd}"
    ".sxd-turn-idx{color:#5b6af0;font-weight:700;font-size:12px;flex:none;margin-top:1px}"
    ".sxd-user-text{flex:1;white-space:pre-wrap;word-break:break-word;font-size:13px}"
    ".sxd-caret{color:#aaa;flex:none}"
    ".sxd-steps{padding:6px 16px 14px;border-top:1px solid #eef0f6}"
    ".sxd-asst{white-space:pre-wrap;word-break:break-word;font-size:13px;line-height:1.55;"
    "padding:8px 0;color:#2b2a33}"
    ".sxd-sys{white-space:pre-wrap;font-size:12px;color:#c62828;background:#ffebee;"
    "border-radius:6px;padding:6px 10px;margin:6px 0}"
    ".sxd-tool{border:1px solid #e8eaf2;border-radius:8px;margin:8px 0;overflow:hidden}"
    ".sxd-tool-name{background:#f4f5fa;padding:5px 10px;font-size:12px;font-weight:600;color:#555}"
    ".sxd-tool-in{margin:0;padding:8px 10px;font-size:11px;background:#fbfbfd;white-space:pre-wrap;"
    "word-break:break-word;color:#444;border-top:1px solid #eee}"
    ".sxd-tool-out{margin:0;padding:8px 10px;font-size:11px;background:#f6fff6;white-space:pre-wrap;"
    "word-break:break-word;color:#2e5233;border-top:1px solid #eee;max-height:280px;overflow:auto}"
    ".sxd-err{color:#c62828;padding:20px}.sxd-empty{color:#999;padding:20px}"
)

_COMPONENT_TEMPLATE = _COMPONENT_TEMPLATE.replace("__STYLE__", _js_string(_STYLE))


# --- orchestration -----------------------------------------------------------

def _output_dir() -> str:
    default = os.path.join(
        os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "suixinda"
    )
    path = os.environ.get("MOSS_SUIXINDA_DIR", default)
    os.makedirs(path, exist_ok=True)
    return path


def _safe_slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", value or "").strip("-") or "session"


def build_suixinda_component(
    meta: dict,
    messages: list[dict],
    turn_range: dict | None,
    *,
    upload=upload_data_json,
    output_dir: str | None = None,
) -> dict:
    """Full one-shot export: normalise -> upload data JSON -> write local .js.

    The .js is written locally and never uploaded (uploading mangles the Chinese
    text, and the user drops the file into SuiXinDa by hand). ``upload`` is a
    seam for tests.
    """
    data = build_replay_data(meta, messages, turn_range)
    if not data["turns"]:
        return {"success": False, "error": "No messages in the selected range"}

    out_dir = output_dir or _output_dir()
    sid = _safe_slug(meta.get("tmuxSession") or meta.get("sessionId") or "session")
    turn_suffix = ""
    if turn_range and turn_range.get("start"):
        turn_suffix = f"-turns{turn_range['start']}-{turn_range.get('end') or turn_range['start']}"
    stamp = int(time.time())
    base = f"moss-{sid}{turn_suffix}-{stamp}"

    data_local = os.path.join(out_dir, f"{base}.data.json")
    with open(data_local, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)

    upload_result = upload(data_local, f"{base}.data.json")
    if not upload_result.get("success"):
        return {"success": False, "error": upload_result.get("error") or "upload failed",
                "dataLocalPath": data_local}

    component = render_component(upload_result["url"])
    js_local = os.path.join(out_dir, f"{base}.SuiXinDa.js")
    with open(js_local, "w", encoding="utf-8") as fh:
        fh.write(component)

    return {
        "success": True,
        "componentPath": js_local,
        "dataLocalPath": data_local,
        "dataUrl": upload_result["url"],
        "turnCount": len(data["turns"]),
        "title": data["title"],
    }
