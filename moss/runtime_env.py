"""Process environment the server and its tmux sessions inherit.

Runs before the app imports anything else, so modules that read the
environment at import time see these values.
"""

import json
import os
import subprocess


def load_runtime_env() -> None:
    # Ensure loopback hosts bypass any external HTTP proxy without clobbering
    # user-configured NO_PROXY entries. Operators can add private CIDRs/domains
    # via MOSS_NO_PROXY_EXTRA.
    existing = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    extra = os.environ.get("MOSS_NO_PROXY_EXTRA", "")
    merged: list[str] = []
    for chunk in (existing, "127.0.0.1,localhost", extra):
        for tok in chunk.split(","):
            tok = tok.strip()
            if tok and tok != "*" and tok not in merged:
                merged.append(tok)
    os.environ["no_proxy"] = ",".join(merged)
    os.environ["NO_PROXY"] = os.environ["no_proxy"]

    # Load secrets into env so tmux sessions inherit API credentials
    try:
        _secrets_script = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "secrets_manager.py")
        if os.path.isfile(_secrets_script):
            _out = subprocess.run(["python3", _secrets_script, "show"], capture_output=True, text=True, timeout=5)
            for line in _out.stdout.strip().split("\n"):
                if "=" in line:
                    k, v = line.split("=", 1)
                    if k in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "HTTP_PROXY") and v:
                        os.environ.setdefault(k, v)
    except Exception:
        pass

    # Load port registry so MOSS routes to the correct model service ports
    try:
        _ports_file = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "ports.json")
        if os.path.isfile(_ports_file):
            with open(_ports_file) as _f:
                _ports = json.loads(_f.read())
            if _ports.get("voice_url"):
                os.environ.setdefault("VOICE_SERVER_URL", _ports["voice_url"])
            elif _ports.get("voice"):
                os.environ.setdefault("VOICE_SERVER_URL", f"http://127.0.0.1:{_ports['voice']}")
            if _ports.get("summary_url"):
                os.environ.setdefault("SUMMARY_SERVER_URL", _ports["summary_url"])
            elif _ports.get("summary"):
                os.environ.setdefault("SUMMARY_SERVER_URL", f"http://127.0.0.1:{_ports['summary']}")
    except Exception:
        pass
