"""CLI entry point for MOSS."""

import argparse
import getpass
import json
import os
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request


def cmd_start(args):
    """Start MOSS server."""
    host_ip = args.host or "0.0.0.0"
    display_ip = host_ip
    if display_ip == "0.0.0.0":
        try:
            result = subprocess.run(
                ["hostname", "-i"], capture_output=True, text=True, timeout=5
            )
            ip = (result.stdout or "").strip().split()
            display_ip = ip[0] if ip else "127.0.0.1"
        except Exception:
            display_ip = "127.0.0.1"

    print(f"Starting MOSS on http://{display_ip}:{args.port}")

    import uvicorn
    uvicorn.run("moss.app:app", host=host_ip, port=args.port)


def cmd_install_claude(args):
    """Install Claude Code CLI (nvm + Node.js + npm package)."""
    env = os.environ.copy()
    moss_home = os.path.expanduser(env.get("MOSS_HOME", "~/.moss"))
    tool_home = os.path.expanduser(env.get("MOSS_TOOL_HOME", os.path.join(moss_home, "tools")))
    nvm_dir = os.path.expanduser(env.get("NVM_DIR", os.path.join(tool_home, "nvm")))
    npm_prefix = os.path.join(tool_home, "npm-global")
    os.makedirs(npm_prefix, exist_ok=True)
    env["MOSS_HOME"] = moss_home
    env["MOSS_TOOL_HOME"] = tool_home
    env["NVM_DIR"] = nvm_dir
    env["PATH"] = os.pathsep.join([
        os.path.join(npm_prefix, "bin"),
        os.path.join(tool_home, "bin"),
        os.path.join(tool_home, "node", "bin"),
        env.get("PATH", ""),
    ])
    if args.proxy:
        env["http_proxy"] = args.proxy
        env["https_proxy"] = args.proxy

    has_nvm = os.path.isfile(os.path.join(nvm_dir, "nvm.sh"))

    if not has_nvm:
        print("[1/3] Installing nvm...")
        env["PROFILE"] = "/dev/null"
        r = subprocess.run(
            "curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | bash",
            shell=True, env=env,
        )
        if r.returncode != 0:
            sys.exit("nvm installation failed")
    else:
        print("[1/3] nvm already installed, skipping")

    bash_with_nvm = f"source {shlex.quote(os.path.join(nvm_dir, 'nvm.sh'))} && "

    print("[2/3] Installing Node.js 22 (LTS)...")
    r = subprocess.run(
        bash_with_nvm + "nvm install 22",
        shell=True, executable="/bin/bash", env=env,
    )
    if r.returncode != 0:
        sys.exit("Node.js installation failed")

    print("[3/3] Installing Claude Code CLI...")
    r = subprocess.run(
        bash_with_nvm + f"npm install -g @anthropic-ai/claude-code --prefix {shlex.quote(npm_prefix)}",
        shell=True, executable="/bin/bash", env=env,
    )
    if r.returncode != 0:
        sys.exit("Claude Code CLI installation failed")

    # Verify
    result = subprocess.run(
        bash_with_nvm + "claude --version",
        shell=True, executable="/bin/bash", env=env,
        capture_output=True, text=True,
    )
    print(f"Installed: {result.stdout.strip()}")
    print(f"Done. Add {os.path.join(npm_prefix, 'bin')} to PATH or source $MOSS_HOME/env.sh, then run `moss setup`.")


def cmd_setup(args):
    """Interactive setup for Claude Code configuration."""
    # Check tmux
    if not shutil.which("tmux"):
        print("Warning: tmux is not installed. Session management requires tmux.")
        print("  Install with: apt-get install -y tmux  (or yum install -y tmux)")
        print()

    moss_home = os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))
    agent_homes = os.path.expanduser(os.environ.get("MOSS_AGENT_HOMES_DIR", os.path.join(moss_home, "agent_homes")))
    claude_dir = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", os.path.join(agent_homes, "bootstrap", "claude")))
    os.makedirs(claude_dir, exist_ok=True)

    # SK key
    sk = input("Enter your Anthropic API key (sk-...): ").strip()
    if not sk:
        sys.exit("API key is required")

    # Base URL
    base_url = input(
        "Enter API base URL [https://api.anthropic.com]: "
    ).strip() or "https://api.anthropic.com"

    # Model
    model = input("Default model [sonnet]: ").strip() or "sonnet"

    key_script = os.path.join(claude_dir, "api_key_helper.sh")
    with open(key_script, "w") as f:
        f.write("#!/usr/bin/env bash\nprintf '%s\\n' " + shlex.quote(sk) + "\n")
    os.chmod(key_script, 0o700)
    print(f"Wrote {key_script}")

    import json
    settings = {
        "apiKeyHelper": key_script,
        "env": {
            "ANTHROPIC_BASE_URL": base_url.rstrip("/"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        },
        "permissions": {
            "allow": ["Bash(*)", "Read", "Write", "Edit", "Glob", "Grep", "WebFetch", "WebSearch"],
            "deny": ["Bash(rm *)", "Bash(* rm *)"],
        },
        "model": model,
    }

    settings_path = os.path.join(claude_dir, "settings.json")
    with open(settings_path, "w") as f:
        json.dump(settings, f, indent=2)
    print(f"Wrote {settings_path}")

    print("\nSetup complete! Run `moss start` to launch MOSS.")


def _default_moss_url() -> str:
    if os.environ.get("MOSS_URL"):
        return os.environ["MOSS_URL"].rstrip("/")
    ports_file = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "ports.json")
    try:
        with open(ports_file) as f:
            ports = json.load(f)
        if ports.get("moss"):
            return f"http://127.0.0.1:{int(ports['moss'])}"
    except Exception:
        pass
    return "http://127.0.0.1:8602"


def _default_user() -> str:
    return (
        os.environ.get("MOSS_OWNER")
        or os.environ.get("MOSS_USER")
        or os.environ.get("CC_OWNER_USERNAME")
        or os.environ.get("USER")
        or getpass.getuser()
        or "shared"
    )


def _access_token() -> str:
    env_tok = os.environ.get("MOSS_ACCESS_TOKEN", "").strip()
    if env_tok:
        return env_tok
    token_file = os.path.join(os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss")), "access_token")
    try:
        with open(token_file, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _user_headers(username: str) -> dict[str, str]:
    username = (username or _default_user()).strip()
    headers = {
        "X-MOSS-Username": username,
        "X-MOSS-User-Id": "user:" + username.lower(),
    }
    tok = _access_token()
    if tok:
        headers["X-MOSS-Token"] = tok
    return headers


def _request_json(method: str, url: str, *, user: str = "", body: dict | None = None) -> dict:
    data = None
    headers = _user_headers(user)
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            text = resp.read().decode()
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")
        try:
            payload = json.loads(text)
        except Exception:
            payload = {"error": text or e.reason}
        payload.setdefault("status", e.code)
        raise RuntimeError(json.dumps(payload, ensure_ascii=False))
    except urllib.error.URLError as e:
        raise RuntimeError(f"MOSS unreachable: {e.reason}")


def _print_result(data, json_output: bool = False):
    if json_output:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if isinstance(data, list):
        for item in data:
            harness = item.get("harness") or item.get("kind") or item.get("agentType") or "agent"
            sid = item.get("sessionId", "")
            name = item.get("tmuxName") or item.get("inTmux") or sid
            cwd = item.get("cwdShort") or item.get("cwd") or ""
            alive = "alive" if item.get("alive") else "dead"
            print(f"{harness:7s} {alive:5s} {sid:42s} {name:24s} {cwd}")
        return
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_agent_start(args):
    url = args.url.rstrip("/")
    work_dir = os.path.abspath(os.path.expanduser(args.dir))
    body = {
        "agentType": args.harness,
        "name": args.name,
        "workDir": work_dir,
        "resumeSessionId": args.resume,
        "dangerousMode": args.dangerous,
    }
    body = {k: v for k, v in body.items() if v not in (None, "")}
    result = _request_json("POST", f"{url}/api/agent/sessions", user=args.user, body=body)
    _print_result(result, args.json)
    if args.attach and result.get("success") and result.get("name"):
        os.execvp("tmux", ["tmux", "attach-session", "-t", result["name"]])


def cmd_agent_list(args):
    url = args.url.rstrip("/")
    qs = urllib.parse.urlencode({"include_dead": str(args.include_dead).lower()})
    result = _request_json("GET", f"{url}/api/agent/sessions?{qs}", user=args.user)
    sessions = result.get("sessions") if isinstance(result, dict) else result
    _print_result(sessions or [], args.json)


def cmd_agent_send(args):
    url = args.url.rstrip("/")
    sid = urllib.parse.quote(args.session_id, safe="")
    result = _request_json(
        "POST",
        f"{url}/api/agent/sessions/{sid}/send",
        user=args.user,
        body={"message": args.message},
    )
    _print_result(result, args.json)


def cmd_agent_status(args):
    url = args.url.rstrip("/")
    sid = urllib.parse.quote(args.session_id, safe="")
    result = _request_json("GET", f"{url}/api/agent/sessions/{sid}/status", user=args.user)
    _print_result(result, args.json)


def cmd_agent_config(args):
    url = args.url.rstrip("/")
    prefix = args.harness
    body = {}
    if args.base_url:
        body[f"{prefix}_base_url"] = args.base_url
    if args.api_key:
        body[f"{prefix}_api_key"] = args.api_key
    if args.model:
        body[f"{prefix}_model"] = args.model
    if prefix == "codex" and args.provider:
        body["codex_provider"] = args.provider
    if body:
        result = _request_json("POST", f"{url}/api/settings/agents", user=args.user, body=body)
    else:
        result = _request_json("GET", f"{url}/api/settings/agents", user=args.user)
        result = result.get(prefix, result)
    _print_result(result, args.json)


def cmd_cluster_status(args):
    url = args.url.rstrip("/")
    result = _request_json("GET", f"{url}/api/cluster/status", user=args.user)
    _print_result(result, args.json)


def cmd_cluster_join(args):
    url = args.url.rstrip("/")
    body = {"url": args.remote_url}
    if args.token:
        body["token"] = args.token
    result = _request_json("POST", f"{url}/api/cluster/join-remote", user=args.user, body=body)
    _print_result(result, args.json)


def cmd_cluster_sessions(args):
    url = args.url.rstrip("/")
    qs = urllib.parse.urlencode({
        "include_dead": str(args.include_dead).lower(),
        "harness": args.harness or "",
    })
    result = _request_json("GET", f"{url}/api/cluster/sessions?{qs}", user=args.user)
    if args.json:
        _print_result(result, True)
        return
    for item in result.get("sessions", []):
        harness = item.get("harness") or item.get("kind") or item.get("agentType") or "agent"
        sid = item.get("globalSessionId") or item.get("sessionId", "")
        name = item.get("tmuxName") or item.get("inTmux") or item.get("sessionId", "")
        cwd = item.get("cwdShort") or item.get("cwd") or ""
        alive = "alive" if item.get("alive") else "dead"
        print(f"{harness:7s} {alive:5s} {sid:72s} {name:24s} {cwd}")


def cmd_cluster_send(args):
    url = args.url.rstrip("/")
    sid = urllib.parse.quote(args.global_session_id, safe="")
    result = _request_json(
        "POST",
        f"{url}/api/cluster/sessions/{sid}/send",
        user=args.user,
        body={"message": args.message},
    )
    _print_result(result, args.json)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="moss",
        description="MOSS — Web UI & session manager for Claude Code",
    )
    sub = parser.add_subparsers(dest="command")

    # start
    p_start = sub.add_parser("start", help="Start MOSS server")
    p_start.add_argument("--port", type=int, default=int(os.environ.get("MOSS_PORT", "8602")))
    p_start.add_argument("--host", default="0.0.0.0")

    # install-claude
    p_install = sub.add_parser("install-claude", help="Install Claude Code CLI")
    p_install.add_argument("--proxy", help="HTTP proxy URL for downloads")

    # setup
    sub.add_parser("setup", help="Interactive Claude Code configuration")

    # agent
    p_agent = sub.add_parser("agent", help="Manage agent sessions through MOSS")
    agent_sub = p_agent.add_subparsers(dest="agent_command")

    def add_common(p):
        p.add_argument("--url", default=_default_moss_url(), help="MOSS base URL")
        p.add_argument("--user", default=_default_user(), help="Logical MOSS username")
        p.add_argument("--json", action="store_true", help="Print raw JSON")

    p_agent_start = agent_sub.add_parser("start", help="Start an agent session via MOSS")
    p_agent_start.add_argument("harness", choices=["claude", "codex", "agy", "hermes"])
    p_agent_start.add_argument("--dir", "--cwd", "-C", dest="dir", default=os.getcwd(), help="Working directory")
    p_agent_start.add_argument("--name", help="Tmux session name")
    p_agent_start.add_argument("--resume", help="Harness session ID to resume")
    p_agent_start.add_argument("--dangerous", action="store_true", default=True, help="Enable auto-approve/dangerous mode")
    p_agent_start.add_argument("--safe", action="store_false", dest="dangerous", help="Disable dangerous mode where supported")
    p_agent_start.add_argument("--attach", "-a", action="store_true", help="Attach to the tmux session after creation")
    add_common(p_agent_start)

    p_agent_list = agent_sub.add_parser("list", help="List agent sessions visible to this MOSS user")
    p_agent_list.add_argument("--include-dead", action="store_true", help="Include dead sessions")
    add_common(p_agent_list)

    p_agent_send = agent_sub.add_parser("send", help="Send a message to an agent session")
    p_agent_send.add_argument("session_id")
    p_agent_send.add_argument("message")
    add_common(p_agent_send)

    p_agent_status = agent_sub.add_parser("status", help="Show agent session status")
    p_agent_status.add_argument("session_id")
    add_common(p_agent_status)

    p_agent_config = agent_sub.add_parser("config", help="Set or show per-owner harness config")
    p_agent_config.add_argument("harness", choices=["claude", "codex", "agy", "hermes"])
    p_agent_config.add_argument("--base-url")
    p_agent_config.add_argument("--api-key")
    p_agent_config.add_argument("--model")
    p_agent_config.add_argument("--provider", help="Codex/Hermes provider name")
    add_common(p_agent_config)

    # cluster
    p_cluster = sub.add_parser("cluster", help="Join and use a multi-master MOSS cluster")
    cluster_sub = p_cluster.add_subparsers(dest="cluster_command")

    p_cluster_status = cluster_sub.add_parser("status", help="Show local cluster peers")
    add_common(p_cluster_status)

    p_cluster_join = cluster_sub.add_parser("join", help="Join this MOSS node to another MOSS node")
    p_cluster_join.add_argument("remote_url", help="Existing MOSS base URL, e.g. http://10.x.x.x:8602")
    p_cluster_join.add_argument("--token", default=os.environ.get("MOSS_CLUSTER_SECRET", ""), help="Cluster join token")
    add_common(p_cluster_join)

    p_cluster_sessions = cluster_sub.add_parser("sessions", help="List sessions across joined MOSS peers")
    p_cluster_sessions.add_argument("--include-dead", action="store_true", help="Include dead sessions")
    p_cluster_sessions.add_argument("--harness", choices=["", "claude", "codex", "agy", "hermes"], default="")
    add_common(p_cluster_sessions)

    p_cluster_send = cluster_sub.add_parser("send", help="Send to a global MOSS session id")
    p_cluster_send.add_argument("global_session_id")
    p_cluster_send.add_argument("message")
    add_common(p_cluster_send)

    args = parser.parse_args(argv)
    if args.command == "start":
        cmd_start(args)
    elif args.command == "install-claude":
        cmd_install_claude(args)
    elif args.command == "setup":
        cmd_setup(args)
    elif args.command == "agent":
        if args.agent_command == "start":
            cmd_agent_start(args)
        elif args.agent_command == "list":
            cmd_agent_list(args)
        elif args.agent_command == "send":
            cmd_agent_send(args)
        elif args.agent_command == "status":
            cmd_agent_status(args)
        elif args.agent_command == "config":
            cmd_agent_config(args)
        else:
            p_agent.print_help()
    elif args.command == "cluster":
        if args.cluster_command == "status":
            cmd_cluster_status(args)
        elif args.cluster_command == "join":
            cmd_cluster_join(args)
        elif args.cluster_command == "sessions":
            cmd_cluster_sessions(args)
        elif args.cluster_command == "send":
            cmd_cluster_send(args)
        else:
            p_cluster.print_help()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
