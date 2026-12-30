"""Regression tests for setup.py compatibility, pyproject.toml integrity, and bootstrap preflight/diagnostics."""

from __future__ import annotations

import builtins
import importlib.util
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _load_setup_module(monkeypatch=None, block_tomllib: bool = False):
    """Import setup.py helpers without invoking setuptools.setup()."""
    spec = importlib.util.spec_from_file_location("_moss_setup_under_test", ROOT / "setup.py")
    assert spec and spec.loader
    captured = {}

    import types

    fake_setuptools = types.ModuleType("setuptools")
    fake_setuptools.find_packages = lambda **kw: ["moss"]
    fake_setuptools.setup = lambda **kw: captured.update(kw)

    orig_import = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
        if block_tomllib and name == "tomllib":
            raise ModuleNotFoundError("blocked for fallback test")
        if name == "setuptools":
            return fake_setuptools
        return orig_import(name, globals, locals, fromlist, level)

    if monkeypatch is not None:
        monkeypatch.setattr(builtins, "__import__", guarded_import)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, captured
    try:
        builtins.__import__ = guarded_import
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, captured
    finally:
        builtins.__import__ = orig_import


def test_setup_py_matches_pyproject_metadata_with_and_without_tomllib(monkeypatch):
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj = pyproject["project"]

    for block_tomllib in (False, True):
        _, setup_kwargs = _load_setup_module(monkeypatch, block_tomllib=block_tomllib)
        assert setup_kwargs["name"] == proj["name"]
        assert setup_kwargs["version"] == proj["version"]
        assert setup_kwargs["python_requires"] == proj["requires-python"]
        assert setup_kwargs["install_requires"] == proj["dependencies"]
        assert "moss=moss.cli:main" in setup_kwargs["entry_points"]["console_scripts"]
        assert setup_kwargs["package_data"]["moss"] == pyproject["tool"]["setuptools"]["package-data"]["moss"]
        assert setup_kwargs["include_package_data"] is True


def test_pyproject_references_existing_entrypoint_and_package_data():
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert (ROOT / "setup.py").is_file()
    assert (ROOT / "moss" / "cli.py").is_file()
    assert (ROOT / "moss" / "start_claude_tmux.sh").is_file()
    assert (ROOT / "moss" / "static" / "index.html").is_file()
    deps = pyproject["project"]["dependencies"]
    for core in ("fastapi", "uvicorn", "httpx", "websockets", "python-multipart", "requests", "mcp", "cryptography", "pyyaml"):
        assert any(d.lower().startswith(core) for d in deps), f"Missing {core} in pyproject.toml dependencies"


def test_bootstrap_shell_syntax_valid():
    proc = subprocess.run(["bash", "-n", str(ROOT / "scripts" / "bootstrap.sh")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_bootstrap_preflight_rejects_python_below_3_10_with_diagnostics(tmp_path):
    fake_py = tmp_path / "python38"
    fake_py.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "  *version_info*print*) echo '3.8.18'; exit 0 ;;\n"
        "  *version_info*) exit 1 ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "MOSS_HOME": str(tmp_path / "moss"),
        "MOSS_SKIP_INSTALL": "1",
        "MOSS_SKIP_START": "1",
        "MOSS_SINGLE_TENANT": "1",
        "APP_PYTHON": str(fake_py),
        "NO_COLOR": "1",
    }
    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "bootstrap.sh")],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "Python >= 3.10" in combined
    assert "安装诊断报告" in combined


@pytest.mark.parametrize(
    "sample_error,expected_hint",
    [
        ('ERROR: File "setup.py" not found. editable mode currently requires a setup.py', "setup.py"),
        ("OSError: [Errno 28] No space left on device", "磁盘空间不足"),
        ("error: externally-managed-environment EXTERNALLY-MANAGED", "PEP 668"),
        ("pip._vendor.urllib3.exceptions.ProxyError: Cannot connect to proxy", "代理"),
        ("ERROR: Cannot uninstall PyJWT: uninstall-no-record-file", "虚拟环境"),
    ],
)
def test_bootstrap_diagnose_install_log_and_secret_redaction(tmp_path, sample_error, expected_hint):
    log_file = tmp_path / "install.log"
    log_file.write_text(
        "Connecting via http://alice:supersecret@proxy.internal:8080\n"
        "Authorization: Bearer tok_secret_1234567890\n"
        "Key: sk-secretvalue9876543210\n"
        + sample_error
        + "\n",
        encoding="utf-8",
    )
    script = (ROOT / "scripts" / "bootstrap.sh").read_text(encoding="utf-8")
    # Extract _redact_sensitive and _diagnose_install_log and test them directly.
    helper_start = script.index("_redact_sensitive() {")
    helper_end = script.index("_on_bootstrap_error() {")
    snippet = (
        'APP_PYTHON="python3"\nPROJECT_DIR="/repo"\nMOSS_HOME="/tmp/moss"\n'
        + script[helper_start:helper_end]
        + f'\n_diagnose_install_log "{log_file}"\n'
        + f'cat "{log_file}" | _redact_sensitive\n'
    )
    proc = subprocess.run(["bash", "-c", snippet], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert expected_hint in lines[0]
    redacted = "\n".join(lines[1:])
    assert "supersecret" not in redacted
    assert "tok_secret_1234567890" not in redacted
    assert "sk-secretvalue9876543210" not in redacted
    assert "***REDACTED***" in redacted


def test_bootstrap_preflight_and_summary_dashboard_end_to_end(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    moss_home = tmp_path / "moss"
    log_file = tmp_path / "bootstrap.log"
    env = {
        **os.environ,
        "HOME": str(home),
        "MOSS_HOME": str(moss_home),
        "MOSS_TOOL_HOME": str(tmp_path / "tools"),
        "MOSS_AGENT_HOMES_DIR": str(tmp_path / "homes"),
        "MOSS_SINGLE_TENANT": "1",
        "MOSS_SKIP_INSTALL": "1",
        "MOSS_SKIP_START": "1",
        "MOSS_INSTALL_LOG": str(log_file),
        "APP_PYTHON": sys.executable,
        "NO_COLOR": "1",
    }
    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "bootstrap.sh")],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Step 1/4 · 环境预检" in proc.stdout
    assert "pyproject.toml + setup.py + moss/* 完整" in proc.stdout
    assert "Step 2/4 · 安装 MOSS 与 Python 依赖" in proc.stdout
    assert "Step 3/4 · 检测 Agent CLI 与配置" in proc.stdout
    assert "MOSS 安装自检汇总" in proc.stdout
    assert "ebill.baidu-int.com" not in (proc.stdout + proc.stderr)
    assert "baidu-int" not in (proc.stdout + proc.stderr)
    assert (moss_home / "app_python.sh").is_file()
    assert log_file.is_file()


def test_bootstrap_reuses_existing_claude_and_codex_without_prompting_or_fabricating_gateway(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    for cli_name, ver in (("claude", "2.1.99 (Claude Code)"), ("codex", "codex-cli 0.177.0")):
        p = fake_bin / cli_name
        p.write_text(f"#!/bin/sh\necho '{ver}'\n", encoding="utf-8")
        p.chmod(0o755)
    moss_home = tmp_path / "moss"
    env = {
        **os.environ,
        "HOME": str(home),
        "PATH": f"{fake_bin}:{os.environ['PATH']}",
        "MOSS_HOME": str(moss_home),
        "MOSS_TOOL_HOME": str(tmp_path / "tools"),
        "MOSS_AGENT_HOMES_DIR": str(tmp_path / "homes"),
        "MOSS_SKIP_START": "1",
        "APP_PYTHON": sys.executable,
        "NO_COLOR": "1",
    }
    for var in ("MOSS_PROVIDER_BASE_URL", "MOSS_SK", "MOSS_OWNER", "MOSS_HARNESSES", "MOSS_SKIP_INSTALL", "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "CODEX_BASE_URL", "CODEX_API_KEY"):
        env.pop(var, None)

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "bootstrap.sh")],
        cwd=str(ROOT),
        env=env,
        input="",
        capture_output=True,
        text=True,
        timeout=60,
    )
    combined = proc.stdout + proc.stderr
    assert proc.returncode == 0, combined
    assert "默认配置模式: system" in combined
    assert "ebill.baidu-int.com" not in combined
    assert "baidu-int" not in combined
    assert "本机已检测到 Claude Code 与 Codex CLI，跳过重复安装" in combined
    assert "Downloading Node" not in combined
    assert not (tmp_path / "homes" / "bootstrap" / "claude" / "settings.json").exists()
    assert not (tmp_path / "homes" / "bootstrap" / "codex" / "config.toml").exists()


def test_ui_and_restart_script_have_no_internal_ebill_placeholders():
    html = (ROOT / "moss" / "static" / "index.html").read_text(encoding="utf-8")
    restart_sh = (ROOT / "scripts" / "restart_moss.sh").read_text(encoding="utf-8")
    assert "ebill.baidu-int.com" not in html
    assert "baidu-int.com" not in restart_sh
    proc = subprocess.run(["bash", "-n", str(ROOT / "scripts" / "restart_moss.sh")], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_open_source_security_hardening(tmp_path):
    from moss import access_gate, auth
    from moss.api import files as files_api

    # 1. No hardcoded personal admin username
    assert not auth.CurrentUser("user:random_person", "random_person", True).is_admin

    # 2. Cross-origin WebSocket / mutating Origin check blocks CSWSH
    assert access_gate._origin_allowed({b"host": b"127.0.0.1:8602", b"origin": b"http://127.0.0.1:8602"}) is True
    assert access_gate._origin_allowed({b"host": b"127.0.0.1:8602", b"origin": b"https://evil.example"}) is False

    # 3. /share blocks ~/.moss and ~/.ssh credential paths
    assert files_api._is_blocked_share_path(os.path.expanduser("~/.moss/agent_secrets.enc")) is True
    assert files_api._is_blocked_share_path(os.path.expanduser("~/.ssh/id_rsa")) is True
    normal_file = tmp_path / "readme.md"
    normal_file.write_text("# ok\n", encoding="utf-8")
    assert files_api._is_blocked_share_path(str(normal_file)) is False


@pytest.mark.parametrize("bind_host,expected_label", [
    ("127.0.0.1", "127.0.0.1 (仅本机访问)"),
    ("0.0.0.0", "0.0.0.0 (允许局域网/远程访问)"),
])
def test_bootstrap_prints_bind_host_port_and_access_token_without_logging_secret(tmp_path, bind_host, expected_label):
    home = tmp_path / "home"
    home.mkdir()
    moss_home = tmp_path / "moss"
    log_file = tmp_path / "bootstrap.log"
    env = {
        **os.environ,
        "HOME": str(home),
        "MOSS_HOME": str(moss_home),
        "MOSS_TOOL_HOME": str(tmp_path / "tools"),
        "MOSS_AGENT_HOMES_DIR": str(tmp_path / "homes"),
        "MOSS_HOST": bind_host,
        "MOSS_PORT": "8765",
        "MOSS_SKIP_INSTALL": "1",
        "MOSS_SKIP_START": "1",
        "MOSS_INSTALL_LOG": str(log_file),
        "APP_PYTHON": sys.executable,
        "NO_COLOR": "1",
    }
    env.pop("MOSS_ACCESS_TOKEN", None)
    env.pop("MOSS_ACCESS_GATE", None)

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "bootstrap.sh")],
        cwd=str(ROOT),
        env=env,
        input="",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    token_file = moss_home / "access_token"
    assert token_file.is_file()
    assert (token_file.stat().st_mode & 0o777) == 0o600
    token = token_file.read_text(encoding="utf-8").strip()
    assert len(token) >= 20
    assert expected_label in proc.stdout
    assert "8765" in proc.stdout
    assert token in proc.stdout
    assert f"export MOSS_HOST='{bind_host}'" in (moss_home / "env.sh").read_text(encoding="utf-8")
    assert "export MOSS_PORT='8765'" in (moss_home / "env.sh").read_text(encoding="utf-8")
    # Secret token must never leak into bootstrap install log.
    assert token not in log_file.read_text(encoding="utf-8")


def test_bootstrap_persists_custom_access_token_from_env_and_overwrites_safely(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    moss_home = tmp_path / "moss"
    moss_home.mkdir()
    token_file = moss_home / "access_token"
    token_file.write_text("old-token-value\n", encoding="utf-8")
    log_file = tmp_path / "bootstrap.log"
    custom = "MyCustomMossPass_2026!"
    env = {
        **os.environ,
        "HOME": str(home),
        "MOSS_HOME": str(moss_home),
        "MOSS_TOOL_HOME": str(tmp_path / "tools"),
        "MOSS_AGENT_HOMES_DIR": str(tmp_path / "homes"),
        "MOSS_HOST": "0.0.0.0",
        "MOSS_PORT": "8610",
        "MOSS_ACCESS_TOKEN": custom,
        "MOSS_SKIP_INSTALL": "1",
        "MOSS_SKIP_START": "1",
        "MOSS_INSTALL_LOG": str(log_file),
        "APP_PYTHON": sys.executable,
        "NO_COLOR": "1",
    }
    env.pop("MOSS_ACCESS_GATE", None)

    proc = subprocess.run(
        ["bash", str(ROOT / "scripts" / "bootstrap.sh")],
        cwd=str(ROOT),
        env=env,
        input="",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert token_file.read_text(encoding="utf-8").strip() == custom
    assert (token_file.stat().st_mode & 0o777) == 0o600
    assert custom in proc.stdout
    assert custom not in log_file.read_text(encoding="utf-8")


def test_bootstrap_interactive_pty_selects_host_port_and_custom_token(tmp_path):
    import pty
    import select
    import time

    home = tmp_path / "home"
    home.mkdir()
    moss_home = tmp_path / "moss"
    log_file = tmp_path / "bootstrap.log"
    custom = "InteractiveToken_2026!"
    env = {
        **os.environ,
        "HOME": str(home),
        "MOSS_HOME": str(moss_home),
        "MOSS_TOOL_HOME": str(tmp_path / "tools"),
        "MOSS_AGENT_HOMES_DIR": str(tmp_path / "homes"),
        "MOSS_SKIP_INSTALL": "1",
        "MOSS_SKIP_START": "1",
        "MOSS_INSTALL_LOG": str(log_file),
        "APP_PYTHON": sys.executable,
        "NO_COLOR": "1",
    }
    for var in ("MOSS_HOST", "MOSS_PORT", "MOSS_ACCESS_TOKEN", "MOSS_ACCESS_GATE"):
        env.pop(var, None)

    master_fd, slave_fd = pty.openpty()
    proc = subprocess.Popen(
        ["bash", str(ROOT / "scripts" / "bootstrap.sh")],
        cwd=str(ROOT),
        env=env,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        close_fds=True,
    )
    os.close(slave_fd)

    answers = [
        ("请选择监听方式", b"1\n"),
        ("监听端口", b"8899\n"),
        ("请选择鉴权方式", b"2\n"),
        ("请输入自定义鉴权密码", (custom + "\n").encode("utf-8")),
    ]
    ans_idx = 0
    buf = ""
    deadline = time.time() + 45
    try:
        while time.time() < deadline:
            r, _, _ = select.select([master_fd], [], [], 0.2)
            if r:
                try:
                    chunk = os.read(master_fd, 4096).decode("utf-8", errors="replace")
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while ans_idx < len(answers) and answers[ans_idx][0] in buf:
                    os.write(master_fd, answers[ans_idx][1])
                    ans_idx += 1
            elif proc.poll() is not None:
                break
        proc.wait(timeout=10)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass

    assert proc.returncode == 0, buf
    assert ans_idx == len(answers), f"Only answered {ans_idx}/{len(answers)} prompts:\n{buf}"
    token_file = moss_home / "access_token"
    assert token_file.read_text(encoding="utf-8").strip() == custom
    assert (token_file.stat().st_mode & 0o777) == 0o600
    assert "127.0.0.1 (仅本机访问)" in buf
    assert "8899" in buf
    assert custom in buf
    assert "export MOSS_HOST='127.0.0.1'" in (moss_home / "env.sh").read_text(encoding="utf-8")
    assert "export MOSS_PORT='8899'" in (moss_home / "env.sh").read_text(encoding="utf-8")
    assert custom not in log_file.read_text(encoding="utf-8")
