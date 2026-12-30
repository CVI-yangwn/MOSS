#!/bin/bash
# MOSS One-Key Bootstrap
# Usage: bash scripts/bootstrap.sh
#
# Flow:
#   1. Preflight environment checks (OS, disk, Python >= 3.10, pip/venv, tools)
#   2. Install MOSS package & Python dependencies (auto-isolated venv if needed)
#   3. Detect existing Agent CLIs (only offer to install missing ones) & config
#   4. Start MOSS service (+ ttyd Web Terminal) & print readiness summary
#
# Optional environment variables (non-interactive / advanced):
#   MOSS_PORT=8602          web service listen port (default: 8602)
#   MOSS_OWNER=<username>   multi-user owner isolation under agent_homes/<slug>
#   MOSS_PROVIDER_BASE_URL  custom API gateway base URL (empty = native system mode)
#   MOSS_SK=sk-xxx          API key paired with MOSS_PROVIDER_BASE_URL
#   MOSS_SKIP_INSTALL=1     skip installing missing Node/Claude/Codex/ttyd CLIs
#   MOSS_HARNESSES=a,b      explicitly select harness CLIs to install (claude,codex)
#   MOSS_SKIP_START=1       run checks/installs only — do not start/touch live service
#   MOSS_RECONFIGURE=1      interactively customize state paths, proxy, or custom API keys
#   Example: MOSS_PORT=8602 bash scripts/bootstrap.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
_MOSS_PORT_PRESET="${MOSS_PORT+x}"
_MOSS_HOST_PRESET="${MOSS_HOST+x}"
_MOSS_AGENT_HOMES_DIR_PRESET="${MOSS_AGENT_HOMES_DIR+x}"
_MOSS_TOOL_HOME_PRESET="${MOSS_TOOL_HOME+x}"
_MOSS_BOOTSTRAP_CLI_HOME_PRESET="${MOSS_BOOTSTRAP_CLI_HOME+x}"
_CLAUDE_CONFIG_DIR_PRESET="${CLAUDE_CONFIG_DIR+x}"
_CODEX_HOME_PRESET="${CODEX_HOME+x}"
_CODEX_CONFIG_DIR_PRESET="${CODEX_CONFIG_DIR+x}"
_PI_HOME_PRESET="${PI_HOME+x}"
_NVM_DIR_PRESET="${NVM_DIR+x}"
MOSS_HOME="${MOSS_HOME:-$HOME/.moss}"
MOSS_AGENT_HOMES_DIR="${MOSS_AGENT_HOMES_DIR:-$MOSS_HOME/agent_homes}"
MOSS_TOOL_HOME="${MOSS_TOOL_HOME:-$MOSS_HOME/tools}"

# Default to native system mode (no hardcoded third-party gateway URL).
# Users who run a custom gateway can pass MOSS_PROVIDER_BASE_URL + MOSS_SK,
# or configure isolated mode later in Web UI Settings.
MOSS_PROVIDER_BASE_URL="${MOSS_PROVIDER_BASE_URL:-}"
MOSS_SKIP_INSTALL="${MOSS_SKIP_INSTALL:-0}"

# Owner isolation: MOSS_OWNER scopes harness homes (downloads, config, session
# history) under a per-user agent_homes slug that matches the runtime
# _owner_slug (moss/agent_secrets.py), so several users on one box never
# share binaries, secrets or history.
_owner_slug() {
    local owner="${1:-user:shared}" digest label
    if command -v sha256sum >/dev/null 2>&1; then
        digest=$(printf '%s' "$owner" | sha256sum | cut -c1-12)
    else
        digest=$(printf '%s' "$owner" | shasum -a 256 | cut -c1-12)
    fi
    label=$(printf '%s' "$owner" | sed -E 's/[^A-Za-z0-9_.-]+/_/g; s/^[._-]+//; s/[._-]+$//' | cut -c1-40)
    [ -z "$label" ] && label=shared
    printf '%s-%s' "$label" "$digest"
}
MOSS_OWNER="${MOSS_OWNER:-}"
# Only prompt for multi-user owner name when MOSS_RECONFIGURE=1 is requested.
# Fresh installs default to clean single-tenant system mode without interrupting
# before the banner appears.
if [ -z "$MOSS_OWNER" ] && [ "${MOSS_RECONFIGURE:-0}" = "1" ] && [ "${MOSS_SINGLE_TENANT:-0}" != "1" ] && [ -t 0 ]; then
    printf '\n用户名（回车跳过＝单租户，不单独建 claude-<user>）: ' >&2
    read -r _bootstrap_owner || _bootstrap_owner=""
    MOSS_OWNER="$(printf '%s' "$_bootstrap_owner" | tr -d '[:space:]')"
fi
if [ -n "$MOSS_OWNER" ]; then
    case "$MOSS_OWNER" in *:*) _OWNER_UID="$MOSS_OWNER";; *) _OWNER_UID="user:$MOSS_OWNER";; esac
    export MOSS_DEFAULT_USER="${MOSS_DEFAULT_USER:-${MOSS_OWNER#user:}}"
else
    _OWNER_UID=""
fi
_owner_home_default() {
    if [ -n "$_OWNER_UID" ]; then
        printf '%s/%s' "$MOSS_AGENT_HOMES_DIR" "$(_owner_slug "$_OWNER_UID")"
    else
        printf '%s/bootstrap' "$MOSS_AGENT_HOMES_DIR"
    fi
}
MOSS_BOOTSTRAP_CLI_HOME="${MOSS_BOOTSTRAP_CLI_HOME:-$(_owner_home_default)}"
CLAUDE_CONFIG_DIR="${CLAUDE_CONFIG_DIR:-$MOSS_BOOTSTRAP_CLI_HOME/claude}"
CODEX_HOME="${CODEX_HOME:-$MOSS_BOOTSTRAP_CLI_HOME/codex}"
CODEX_CONFIG_DIR="${CODEX_CONFIG_DIR:-$CODEX_HOME}"
PI_HOME="${PI_HOME:-$MOSS_BOOTSTRAP_CLI_HOME/pi}"
# MOSS_OWNER is an explicit "set up THIS owner" signal. An inherited
# CLAUDE_CONFIG_DIR / CODEX_HOME / PI_HOME from the calling shell
# (an agent session, a sourced profile) must NOT silently redirect per-owner
# setup into a different owner's home — that is how a bootstrap meant for owner
# X ends up writing owner Y's configs. When an owner is named, derive every
# per-harness home from its CLI home. (Use MOSS_BOOTSTRAP_CLI_HOME to point the
# whole owner home elsewhere.)
if [ -n "${MOSS_OWNER:-}" ]; then
    CLAUDE_CONFIG_DIR="$MOSS_BOOTSTRAP_CLI_HOME/claude"
    CODEX_HOME="$MOSS_BOOTSTRAP_CLI_HOME/codex"
    CODEX_CONFIG_DIR="$CODEX_HOME"
    PI_HOME="$MOSS_BOOTSTRAP_CLI_HOME/pi"
fi
export MOSS_HOME MOSS_AGENT_HOMES_DIR MOSS_TOOL_HOME MOSS_BOOTSTRAP_CLI_HOME
export CLAUDE_CONFIG_DIR CODEX_HOME CODEX_CONFIG_DIR PI_HOME

_refresh_tool_env() {
    export NVM_DIR="${NVM_DIR:-$MOSS_TOOL_HOME/nvm}"
    export PATH="$MOSS_TOOL_HOME/npm-global/bin:$MOSS_TOOL_HOME/bin:$MOSS_TOOL_HOME/node/bin:$PATH"
}

_refresh_tool_env

# ─── Python auto-discovery ────────────────────────────────────────────────────
# Find a Python ≥3.10 with MOSS + core deps, or the best available candidate.
_find_app_python() {
    local candidates=(
        "$MOSS_HOME/venv/bin/python"
        "/opt/homebrew/bin/python3"
        "$(command -v python3 2>/dev/null || true)"
        "/usr/local/bin/python3"
        "/usr/local/bin/python"
        "/usr/local/bin/python3.13"
        "/usr/local/bin/python3.12"
        "/usr/local/bin/python3.11"
        "/usr/local/bin/python3.10"
        "/bin/python3.12"
        "/bin/python3.13"
        "/bin/python3.11"
        "/bin/python3.10"
        "/bin/python3"
        "/usr/bin/python3.12"
        "/usr/bin/python3.11"
        "/usr/bin/python3.10"
        "/usr/bin/python3"
    )
    # If APP_PYTHON is explicitly set, honor it first
    if [ -n "${APP_PYTHON:-}" ] && [ -x "$APP_PYTHON" ]; then
        if "$APP_PYTHON" -c "import sys; assert sys.version_info >= (3,10)" 2>/dev/null \
           && "$APP_PYTHON" -c "import moss, uvicorn, fastapi, mcp, cryptography" 2>/dev/null; then
            echo "$APP_PYTHON"; return 0
        fi
        # Explicit APP_PYTHON: return it directly so user override isn't silently ignored
        echo "$APP_PYTHON"; return 1
    fi
    # Also check persisted discovery from prior bootstrap
    if [ -f "$MOSS_HOME/app_python.sh" ]; then
        local persisted
        persisted=$(sed -nE 's/^APP_PYTHON="([^"]+)".*/\1/p' "$MOSS_HOME/app_python.sh" 2>/dev/null | head -1 || true)
        if [ -n "$persisted" ] && [ -x "$persisted" ]; then
            if "$persisted" -c "import sys; assert sys.version_info >= (3,10)" 2>/dev/null \
               && "$persisted" -c "import moss, uvicorn, fastapi, mcp, cryptography" 2>/dev/null; then
                echo "$persisted"; return 0
            fi
        fi
    fi
    # Phase 1: find one with MOSS + deps already installed
    for py in "${candidates[@]}"; do
        [ -n "$py" ] && [ -x "$py" ] || continue
        if "$py" -c "import sys; assert sys.version_info >= (3,10)" 2>/dev/null \
           && "$py" -c "import moss, uvicorn, fastapi, mcp, cryptography" 2>/dev/null; then
            echo "$py"; return 0
        fi
    done
    # Phase 2: find best Python ≥3.10 with pip (deps will be installed later)
    for py in "${candidates[@]}"; do
        [ -n "$py" ] && [ -x "$py" ] || continue
        if "$py" -c "import sys; assert sys.version_info >= (3,10)" 2>/dev/null; then
            if "$py" -m pip --version >/dev/null 2>&1 || "$py" -m ensurepip --default-pip >/dev/null 2>&1; then
                echo "$py"; return 1
            fi
        fi
    done
    # Phase 3: any Python ≥3.10 (pip might be bootstrappable via uv or venv)
    for py in "${candidates[@]}"; do
        [ -n "$py" ] && [ -x "$py" ] || continue
        if "$py" -c "import sys; assert sys.version_info >= (3,10)" 2>/dev/null; then
            echo "$py"; return 1
        fi
    done
    # Phase 4: last resort (will be caught with a clear error in preflight)
    command -v python3 2>/dev/null || echo "/bin/python3"
    return 1
}

SHARED_HTTP_PROXY_DEFAULT="${SHARED_HTTP_PROXY_DEFAULT:-}"
SHARED_NO_PROXY_DEFAULT="127.0.0.1,localhost,10.0.0.0/8,10.*"

# ─── Terminal UI & Diagnostics Framework ─────────────────────────────────────
if [ -z "${NO_COLOR:-}" ] && { [ -t 1 ] || [ "${FORCE_COLOR:-0}" = "1" ]; }; then
    GREEN='\033[0;32m'
    YELLOW='\033[1;33m'
    CYAN='\033[0;36m'
    BLUE='\033[0;34m'
    RED='\033[0;31m'
    BOLD='\033[1m'
    DIM='\033[2m'
    NC='\033[0m'
else
    GREEN=''; YELLOW=''; CYAN=''; BLUE=''; RED=''; BOLD=''; DIM=''; NC=''
fi

_CURRENT_STEP="初始化"
_BOOTSTRAP_FAILED_REPORTED=0
_PREFLIGHT_WARNINGS=0

info()  { printf '%b\n' "${CYAN}  •${NC} $1"; }
ok()    { printf '%b\n' "${GREEN}  ✓${NC} $1"; }
warn()  { printf '%b\n' "${YELLOW}  ⚠${NC} $1"; }
err()   { printf '%b\n' "${RED}  ✗${NC} $1" >&2; }

_ui_banner() {
    local port_disp="${MOSS_PORT:-8602}"
    local owner_disp="${MOSS_OWNER:-single-tenant}"
    printf '\n'
    printf '%b\n' "${CYAN}${BOLD}╭──────────────────────────────────────────────────────────────╮${NC}"
    printf '%b\n' "${CYAN}${BOLD}│${NC}  ${BOLD}MOSS${NC} ${DIM}· Multi-Harness AI Coding Session Control Plane${NC}        ${CYAN}${BOLD}│${NC}"
    printf '%b\n' "${CYAN}${BOLD}│${NC}  ${DIM}Claude Code · Codex · Antigravity (AGY) · Hermes${NC}            ${CYAN}${BOLD}│${NC}"
    printf '%b\n' "${CYAN}${BOLD}╰──────────────────────────────────────────────────────────────╯${NC}"
    printf '%b\n' "  ${DIM}Repo:${NC} $PROJECT_DIR"
    printf '%b\n' "  ${DIM}Home:${NC} $MOSS_HOME   ${DIM}Port:${NC} $port_disp   ${DIM}Owner:${NC} $owner_disp"
    printf '%b\n' "  ${DIM}Log :${NC} $MOSS_INSTALL_LOG"
    printf '\n'
}

_ui_step() {
    local idx="$1" total="$2" title="$3"
    _CURRENT_STEP="Step ${idx}/${total}: ${title}"
    printf '\n%b\n' "${BLUE}${BOLD}╭─ Step ${idx}/${total} · ${title}${NC}"
}

_ui_check() {
    local status="$1" label="$2" detail="$3"
    case "$status" in
        ok)   printf '  %b  %-18s %s\n' "${GREEN}✓${NC}" "$label" "$detail" ;;
        warn) printf '  %b  %-18s %s\n' "${YELLOW}⚠${NC}" "$label" "$detail"
              _PREFLIGHT_WARNINGS=$((_PREFLIGHT_WARNINGS + 1)) ;;
        fail) printf '  %b  %-18s %s\n' "${RED}✗${NC}" "$label" "$detail" >&2 ;;
        *)    printf '  %b  %-18s %s\n' "${CYAN}•${NC}" "$label" "$detail" ;;
    esac
}

_redact_sensitive() {
    sed -E \
        -e 's#(https?://)[^/@[:space:]]+@#\1***@#g' \
        -e 's/\bsk-[A-Za-z0-9._-]{8,}/sk-***REDACTED***/g' \
        -e 's/(Bearer[[:space:]]+)[A-Za-z0-9._-]{8,}/\1***REDACTED***/Ig'
}

_ui_diag_box() {
    local title="$1" cause="$2" hint="$3"
    _BOOTSTRAP_FAILED_REPORTED=1
    printf '\n' >&2
    printf '%b\n' "${RED}${BOLD}╭─ 安装诊断报告 · ${title} ─────────────────────────────────╮${NC}" >&2
    printf '%b\n' "${RED}│${NC}  ${BOLD}失败阶段:${NC} ${_CURRENT_STEP}" >&2
    [ -n "$cause" ] && printf '%b\n' "${RED}│${NC}  ${BOLD}原因定位:${NC} ${cause}" >&2
    [ -n "$hint" ]  && printf '%b\n' "${RED}│${NC}  ${BOLD}修复建议:${NC} ${hint}" >&2
    if [ -n "${MOSS_INSTALL_LOG:-}" ] && [ -s "$MOSS_INSTALL_LOG" ]; then
        printf '%b\n' "${RED}│${NC}  ${BOLD}日志文件:${NC} ${MOSS_INSTALL_LOG}" >&2
        printf '%b\n' "${RED}│${NC}  ${DIM}── 最近日志摘要 (最后 15 行，已脱敏) ──${NC}" >&2
        tail -n 15 "$MOSS_INSTALL_LOG" 2>/dev/null | _redact_sensitive | sed 's/^/│    /' >&2
    fi
    printf '%b\n' "${RED}${BOLD}╰──────────────────────────────────────────────────────────────╯${NC}" >&2
    printf '\n' >&2
}

_diagnose_install_log() {
    local log_file="${1:-$MOSS_INSTALL_LOG}"
    local tail_text=""
    [ -f "$log_file" ] && tail_text="$(tail -n 100 "$log_file" 2>/dev/null || true)"
    if printf '%s' "$tail_text" | grep -qiE 'setup\.py.*not found|editable mode currently requires a setup\.py'; then
        echo "旧版 pip (<21.3) 或缺失 setup.py 导致可编辑安装失败|请先拉取最新代码（已包含 setup.py）并升级 pip：$APP_PYTHON -m pip install -U pip setuptools wheel"
    elif printf '%s' "$tail_text" | grep -qiE 'No space left on device|Errno 28'; then
        echo "磁盘空间不足（通常是 /tmp 或根分区已满）|清理磁盘或指定临时目录：TMPDIR=\"$MOSS_HOME/tmp\" bash scripts/bootstrap.sh"
    elif printf '%s' "$tail_text" | grep -qiE 'EXTERNALLY-MANAGED|ensurepip is not available|No module named .venv.'; then
        echo "系统 Python 受 PEP 668 管控或缺少 python3-venv 模块|Ubuntu/Debian 请先运行：sudo apt-get install -y python3-venv python3-pip，或安装 uv 后重试"
    elif printf '%s' "$tail_text" | grep -qiE 'uninstall-no-record-file|Cannot uninstall'; then
        echo "系统 Python 存在 dpkg 管理的依赖包，pip 无法覆盖|请在独立虚拟环境中安装：python3 -m venv \"$MOSS_HOME/venv\" && \"$MOSS_HOME/venv/bin/pip\" install -e \"$PROJECT_DIR\""
    elif printf '%s' "$tail_text" | grep -qiE 'ProxyError|ConnectionError|ReadTimeoutError|Temporary failure in name resolution|Failed to establish a new connection|SSLError'; then
        echo "无法连接 PyPI 或代理配置异常|检查 HTTP_PROXY/HTTPS_PROXY，或使用国内镜像：\"$APP_PYTHON\" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -e \"$PROJECT_DIR\""
    elif printf '%s' "$tail_text" | grep -qiE 'PermissionError|Permission denied'; then
        echo "目标目录没有写权限|确认当前用户对 $MOSS_HOME 与 $PROJECT_DIR 有读写权限，或改用独立目录 MOSS_HOME=~/.moss"
    elif printf '%s' "$tail_text" | grep -qiE 'Requires-Python|Could not find a version that satisfies'; then
        echo "Python 版本不满足 >=3.10 或依赖源缺少兼容版本|请使用 Python 3.10~3.13（当前：$APP_PYTHON），或更换 PyPI 镜像后重试"
    else
        echo "依赖安装命令返回非零退出码|查看完整日志 $log_file，或手动执行：\"$APP_PYTHON\" -m pip install -v -e \"$PROJECT_DIR\""
    fi
}

_on_bootstrap_error() {
    local code="$1" line="$2"
    if [ "$_BOOTSTRAP_FAILED_REPORTED" = "0" ]; then
        local diag cause hint
        diag="$(_diagnose_install_log "$MOSS_INSTALL_LOG")"
        cause="${diag%%|*} (exit=${code}, line=${line})"
        hint="${diag#*|}"
        _ui_diag_box "安装异常中止" "$cause" "$hint"
    fi
}
trap '_on_bootstrap_error $? $LINENO' ERR

# Safe temp & log dirs (never break when /tmp is 100% full on shared hosts)
_pick_writable_tmp() {
    local cand avail
    for cand in "${TMPDIR:-}" "/tmp" "$MOSS_HOME/tmp"; do
        [ -n "$cand" ] || continue
        mkdir -p "$cand" 2>/dev/null || continue
        [ -w "$cand" ] || continue
        avail=$(df -Pk "$cand" 2>/dev/null | awk 'NR==2 {print $4}')
        if [ -n "$avail" ] && [ "$avail" -ge 262144 ] 2>/dev/null; then
            printf '%s' "$cand"; return 0
        fi
    done
    mkdir -p "$MOSS_HOME/tmp" 2>/dev/null || true
    printf '%s' "$MOSS_HOME/tmp"
}

_MOSS_TMP_DIR="$(_pick_writable_tmp)"
export TMPDIR="${TMPDIR:-$_MOSS_TMP_DIR}"
mkdir -p "$MOSS_HOME/logs" "$_MOSS_TMP_DIR" 2>/dev/null || true
MOSS_INSTALL_LOG="${MOSS_INSTALL_LOG:-$MOSS_HOME/logs/bootstrap_$(date +%Y%m%d_%H%M%S).log}"
if ! : > "$MOSS_INSTALL_LOG" 2>/dev/null; then
    MOSS_INSTALL_LOG="$_MOSS_TMP_DIR/moss_bootstrap.log"
    : > "$MOSS_INSTALL_LOG" 2>/dev/null || MOSS_INSTALL_LOG="/dev/null"
fi

_log_note() {
    printf '[%s] %s\n' "$(date +%H:%M:%S)" "$1" >> "$MOSS_INSTALL_LOG" 2>/dev/null || true
}

_run_logged() {
    local label="$1"; shift
    _log_note ">>> $label: $*"
    "$@" >> "$MOSS_INSTALL_LOG" 2>&1
}

# Check all required Python modules (including moss itself & cryptography)
_check_moss_imports() {
    local py="$1"
    "$py" - <<'PYCHECK' 2>/dev/null
import importlib, importlib.metadata, sys
required = [
    ("moss", "moss"),
    ("moss.app", "moss.app"),
    ("moss.cli", "moss.cli"),
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("httpx", "httpx"),
    ("websockets", "websockets"),
    ("multipart", "python-multipart"),
    ("requests", "requests"),
    ("mcp", "mcp"),
    ("cryptography", "cryptography"),
    ("yaml", "pyyaml"),
]
missing = []
try:
    importlib.metadata.distribution("moss")
except importlib.metadata.PackageNotFoundError:
    missing.append("moss (package metadata not installed — run pip install -e .)")
for mod, pkg in required:
    try:
        importlib.import_module(mod)
    except Exception as exc:
        missing.append(f"{pkg} ({exc.__class__.__name__}: {exc})")
if missing:
    print("\n".join(missing))
    sys.exit(1)
PYCHECK
}

# ─── User-partition self-check ────────────────────────────────────────────────
# Confirm this run's harness homes/history land under an owner-scoped path so
# multiple users on one box never share binaries, secrets or history. Creates
# the partition dirs up front and reports where they resolved.
mkdir -p "$MOSS_BOOTSTRAP_CLI_HOME" "$MOSS_AGENT_HOMES_DIR" "$MOSS_TOOL_HOME" 2>/dev/null || true
_ui_banner
if [ -n "$MOSS_OWNER" ]; then
    if [ "${MOSS_BOOTSTRAP_CLI_HOME#"$MOSS_AGENT_HOMES_DIR"/}" != "$MOSS_BOOTSTRAP_CLI_HOME" ]; then
        ok "Owner $MOSS_OWNER → isolated home $MOSS_BOOTSTRAP_CLI_HOME"
    else
        warn "MOSS_OWNER=$MOSS_OWNER but home isn't under $MOSS_AGENT_HOMES_DIR — users may share files."
    fi
else
    info "Single-tenant home: $MOSS_BOOTSTRAP_CLI_HOME (set MOSS_OWNER=<user> for multi-user isolation)"
fi

_apply_proxy_defaults() {
    local proxy="${HTTP_PROXY:-${http_proxy:-$SHARED_HTTP_PROXY_DEFAULT}}"
    if [ -n "$proxy" ]; then
        export HTTP_PROXY="$proxy"
        export HTTPS_PROXY="${HTTPS_PROXY:-$proxy}"
        export http_proxy="${http_proxy:-$proxy}"
        export https_proxy="${https_proxy:-$proxy}"
    fi
    # Override no_proxy=* which blocks all proxy on some PDC nodes
    if [ "${no_proxy:-}" = "*" ] || [ "${NO_PROXY:-}" = "*" ]; then
        export no_proxy="$SHARED_NO_PROXY_DEFAULT"
        export NO_PROXY="$SHARED_NO_PROXY_DEFAULT"
    else
        export no_proxy="${no_proxy:-$SHARED_NO_PROXY_DEFAULT}"
        export NO_PROXY="${NO_PROXY:-$no_proxy}"
    fi
}

_apply_proxy_defaults

INTERACTIVE=0
[ -t 0 ] && INTERACTIVE=1

_configure_moss_paths() {
    # Only prompt for internal state/tool directories when explicitly reconfiguring.
    if [ "$INTERACTIVE" = "1" ] && [ "${MOSS_RECONFIGURE:-0}" = "1" ]; then
        echo ""
        echo "  State dir holds secrets, per-user homes, and launchers."
        read -p "  MOSS_HOME [$MOSS_HOME]: " input_moss_home || input_moss_home=""
        if [ -n "$input_moss_home" ]; then
            MOSS_HOME="${input_moss_home/#\~/$HOME}"
        fi
        if [ -z "$_MOSS_AGENT_HOMES_DIR_PRESET" ]; then
            MOSS_AGENT_HOMES_DIR="$MOSS_HOME/agent_homes"
        fi
        if [ -z "$_MOSS_TOOL_HOME_PRESET" ]; then
            MOSS_TOOL_HOME="$MOSS_HOME/tools"
        fi
        MOSS_AGENT_HOMES_DIR="${MOSS_AGENT_HOMES_DIR:-$MOSS_HOME/agent_homes}"
        read -p "  MOSS_AGENT_HOMES_DIR [$MOSS_AGENT_HOMES_DIR]: " input_agent_homes || input_agent_homes=""
        if [ -n "$input_agent_homes" ]; then
            MOSS_AGENT_HOMES_DIR="${input_agent_homes/#\~/$HOME}"
        fi
        if [ -z "$_MOSS_BOOTSTRAP_CLI_HOME_PRESET" ]; then
            MOSS_BOOTSTRAP_CLI_HOME="$(_owner_home_default)"
        fi
        MOSS_TOOL_HOME="${MOSS_TOOL_HOME:-$MOSS_HOME/tools}"
        read -p "  MOSS_TOOL_HOME [$MOSS_TOOL_HOME]: " input_tool_home || input_tool_home=""
        if [ -n "$input_tool_home" ]; then
            MOSS_TOOL_HOME="${input_tool_home/#\~/$HOME}"
        fi
        if [ -z "$_NVM_DIR_PRESET" ]; then
            NVM_DIR="$MOSS_TOOL_HOME/nvm"
        fi
        echo ""
        echo "  Extra dirs to symlink skills into (comma-separated; empty = none)."
        read -p "  Skill symlink dirs []: " input_skill_dirs || input_skill_dirs=""
        if [ -n "$input_skill_dirs" ]; then
            MOSS_SKILL_SYMLINK_DIRS="$input_skill_dirs"
        fi
    fi
    MOSS_AGENT_HOMES_DIR="${MOSS_AGENT_HOMES_DIR:-$MOSS_HOME/agent_homes}"
    MOSS_TOOL_HOME="${MOSS_TOOL_HOME:-$MOSS_HOME/tools}"
    if [ -z "$_MOSS_BOOTSTRAP_CLI_HOME_PRESET" ]; then
        MOSS_BOOTSTRAP_CLI_HOME="$(_owner_home_default)"
    fi
    if [ -z "$_CLAUDE_CONFIG_DIR_PRESET" ]; then
        CLAUDE_CONFIG_DIR="$MOSS_BOOTSTRAP_CLI_HOME/claude"
    fi
    if [ -z "$_CODEX_HOME_PRESET" ]; then
        CODEX_HOME="$MOSS_BOOTSTRAP_CLI_HOME/codex"
    fi
    if [ -z "$_CODEX_CONFIG_DIR_PRESET" ]; then
        CODEX_CONFIG_DIR="$CODEX_HOME"
    fi
    if [ -z "$_PI_HOME_PRESET" ]; then
        PI_HOME="$MOSS_BOOTSTRAP_CLI_HOME/pi"
    fi
    if [ -z "$_NVM_DIR_PRESET" ]; then
        NVM_DIR="$MOSS_TOOL_HOME/nvm"
    fi
    export MOSS_HOME MOSS_AGENT_HOMES_DIR MOSS_TOOL_HOME MOSS_BOOTSTRAP_CLI_HOME
    export CLAUDE_CONFIG_DIR CODEX_HOME CODEX_CONFIG_DIR PI_HOME
    _refresh_tool_env
    mkdir -p "$MOSS_HOME" "$MOSS_TOOL_HOME/bin" "$MOSS_TOOL_HOME/npm-global" "$MOSS_BOOTSTRAP_CLI_HOME"
    {
        printf 'export MOSS_HOME=%q\n' "$MOSS_HOME"
        printf 'export MOSS_AGENT_HOMES_DIR=%q\n' "$MOSS_AGENT_HOMES_DIR"
        printf 'export MOSS_TOOL_HOME=%q\n' "$MOSS_TOOL_HOME"
        printf 'export MOSS_BOOTSTRAP_CLI_HOME=%q\n' "$MOSS_BOOTSTRAP_CLI_HOME"
        printf 'export CLAUDE_CONFIG_DIR=%q\n' "$CLAUDE_CONFIG_DIR"
        printf 'export CODEX_HOME=%q\n' "$CODEX_HOME"
        printf 'export CODEX_CONFIG_DIR=%q\n' "$CODEX_CONFIG_DIR"
        printf 'export PI_HOME=%q\n' "$PI_HOME"
        printf 'export NVM_DIR=%q\n' "$MOSS_TOOL_HOME/nvm"
        printf 'export PATH=%q:$PATH\n' "$MOSS_HOME/venv/bin:$MOSS_TOOL_HOME/npm-global/bin:$MOSS_TOOL_HOME/bin:$MOSS_TOOL_HOME/node/bin"
        if [ -n "${MOSS_SKILL_SYMLINK_DIRS:-}" ]; then
            printf 'export MOSS_SKILL_SYMLINK_DIRS=%q\n' "$MOSS_SKILL_SYMLINK_DIRS"
        fi
    } > "$MOSS_HOME/env.sh"
}

_configure_moss_paths

APP_PYTHON=$(_find_app_python) && _py_needs_deps=0 || _py_needs_deps=1

# If the user already has a Claude settings.json, treat it as the source of
# truth: skip prompting for API base URL / key and don't overwrite it.
CLAUDE_SETTINGS_EXISTS=0
if [ -f "$CLAUDE_CONFIG_DIR/settings.json" ]; then
    CLAUDE_SETTINGS_EXISTS=1
fi

# ─── Step 1: Preflight Environment Checks ────────────────────────────────────

_preflight_checks() {
    _ui_step 1 4 "环境预检 (Preflight Checks)"
    local fatal=0
    local os_name arch_name
    os_name="$(uname -s 2>/dev/null || echo unknown)"
    arch_name="$(uname -m 2>/dev/null || echo unknown)"
    _ui_check ok "OS / Arch" "${os_name} ${arch_name}"

    # 1) Project layout integrity
    local missing_files=()
    local f
    for f in pyproject.toml setup.py moss/__init__.py moss/app.py moss/cli.py; do
        [ -f "$PROJECT_DIR/$f" ] || missing_files+=("$f")
    done
    if [ "${#missing_files[@]}" -gt 0 ]; then
        _ui_check fail "Project Files" "缺失关键文件: ${missing_files[*]}"
        _ui_diag_box "项目文件不完整" \
            "仓库目录 $PROJECT_DIR 缺少: ${missing_files[*]}" \
            "请确认已完整 git clone 最新仓库，并在仓库目录下执行 bash scripts/bootstrap.sh"
        exit 1
    else
        _ui_check ok "Project Files" "pyproject.toml + setup.py + moss/* 完整"
    fi

    # 2) Disk space check (MOSS_HOME & TMPDIR)
    local home_kb tmp_kb home_mb tmp_mb
    home_kb=$(df -Pk "$MOSS_HOME" 2>/dev/null | awk 'NR==2 {print $4}')
    tmp_kb=$(df -Pk "$_MOSS_TMP_DIR" 2>/dev/null | awk 'NR==2 {print $4}')
    home_mb=$(( ${home_kb:-0} / 1024 ))
    tmp_mb=$(( ${tmp_kb:-0} / 1024 ))
    if [ -n "$home_kb" ] && [ "$home_kb" -lt 51200 ] 2>/dev/null; then
        _ui_check fail "Disk Space" "$MOSS_HOME 仅剩 ${home_mb}MB（至少需要 50MB）"
        fatal=1
    elif [ -n "$home_kb" ] && [ "$home_kb" -lt 262144 ] 2>/dev/null; then
        _ui_check warn "Disk Space" "$MOSS_HOME 剩余 ${home_mb}MB（空间偏紧，建议 >=256MB）"
    else
        _ui_check ok "Disk Space" "MOSS_HOME 可用 ${home_mb}MB · TMPDIR=${_MOSS_TMP_DIR} 可用 ${tmp_mb}MB"
    fi

    # 3) Python interpreter & version >= 3.10
    if [ ! -x "$APP_PYTHON" ]; then
        _ui_check fail "Python" "未找到可执行 Python 解释器 ($APP_PYTHON)"
        fatal=1
    else
        local py_ver py_ok
        py_ver="$("$APP_PYTHON" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null || echo unknown)"
        if "$APP_PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
            py_ok=1
            _ui_check ok "Python" "v${py_ver} (${APP_PYTHON})"
        else
            py_ok=0
            _ui_check fail "Python" "v${py_ver} (${APP_PYTHON}) — MOSS 需要 Python >= 3.10"
            fatal=1
        fi
    fi

    # 4) pip / venv / uv readiness
    if [ "$fatal" = "0" ]; then
        local pip_ver="" venv_status="no" uv_status="no"
        if "$APP_PYTHON" -m pip --version >/dev/null 2>&1; then
            pip_ver="$("$APP_PYTHON" -m pip --version 2>/dev/null | awk '{print $2}')"
        fi
        "$APP_PYTHON" -c "import venv" 2>/dev/null && venv_status="yes"
        command -v uv >/dev/null 2>&1 && uv_status="$(uv --version 2>/dev/null | awk '{print $2}')"
        if [ -n "$pip_ver" ]; then
            local pip_major pip_minor
            pip_major="$(printf '%s' "$pip_ver" | cut -d. -f1)"
            pip_minor="$(printf '%s' "$pip_ver" | cut -d. -f2)"
            if [ "${pip_major:-0}" -lt 21 ] || { [ "${pip_major:-0}" -eq 21 ] && [ "${pip_minor:-0}" -lt 3 ]; }; then
                _ui_check warn "Packaging" "pip v${pip_ver} (<21.3，将启用 setup.py 兼容模式并尝试升级 pip), venv=${venv_status}, uv=${uv_status}"
            else
                _ui_check ok "Packaging" "pip v${pip_ver}, venv=${venv_status}, uv=${uv_status}"
            fi
        elif [ "$uv_status" != "no" ]; then
            _ui_check ok "Packaging" "uv v${uv_status} (pip 未安装，将使用 uv)"
        else
            _ui_check warn "Packaging" "未检测到 pip/uv (venv=${venv_status})，安装步骤将尝试 ensurepip / uv"
        fi
    fi

    # 5) System tools (tmux / curl / git / node)
    local tool_summary=""
    if command -v tmux >/dev/null 2>&1; then
        tool_summary="tmux $(tmux -V 2>/dev/null | awk '{print $2}')"
    else
        tool_summary="tmux(缺失,将自动安装)"
    fi
    command -v curl >/dev/null 2>&1 && tool_summary="$tool_summary · curl ✓" || tool_summary="$tool_summary · curl ✗"
    command -v git  >/dev/null 2>&1 && tool_summary="$tool_summary · git ✓"  || tool_summary="$tool_summary · git ✗"
    if command -v node >/dev/null 2>&1; then
        tool_summary="$tool_summary · node $(node -v 2>/dev/null)"
    else
        tool_summary="$tool_summary · node(按需安装)"
    fi
    if command -v tmux >/dev/null 2>&1 && command -v curl >/dev/null 2>&1; then
        _ui_check ok "System Tools" "$tool_summary"
    else
        _ui_check warn "System Tools" "$tool_summary"
    fi

    # 6) Proxy state (redacted)
    local eff_proxy="${HTTP_PROXY:-${http_proxy:-}}"
    if [ -n "$eff_proxy" ]; then
        _ui_check info "Network" "HTTP_PROXY=$(printf '%s' "$eff_proxy" | _redact_sensitive)"
    else
        _ui_check info "Network" "直连模式 (未设置 HTTP_PROXY)"
    fi

    if [ "$fatal" != "0" ]; then
        _ui_diag_box "环境预检未通过" \
            "基础运行环境不满足要求（请查看上方标红 ✗ 项）" \
            "请先安装 Python >= 3.10（例如 apt install python3.12 python3.12-venv 或 conda / uv），再通过 APP_PYTHON=/path/to/python3.12 bash scripts/bootstrap.sh 重试"
        exit 1
    fi
}

_write_access_token() {
    # Atomically persist a custom access token to $MOSS_HOME/access_token with mode 0600.
    local token_val="$1"
    MOSS_HOME="$MOSS_HOME" _MOSS_TOKEN_TO_WRITE="$token_val" "$APP_PYTHON" - <<'PYTOK' 2>/dev/null
import os, sys
tok = os.environ.get("_MOSS_TOKEN_TO_WRITE", "").strip()
if not tok or any(ch in tok for ch in "\r\n\0"):
    sys.exit(1)
moss_home = os.path.expanduser(os.environ.get("MOSS_HOME", "~/.moss"))
os.makedirs(moss_home, exist_ok=True)
target = os.path.join(moss_home, "access_token")
tmp = target + f".tmp.{os.getpid()}"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.write(tok + "\n")
os.chmod(tmp, 0o600)
os.replace(tmp, target)
PYTOK
}

_prompt_service_config() {
    PORT="${MOSS_PORT:-8602}"
    BIND_HOST="${MOSS_HOST:-0.0.0.0}"

    if [ "$INTERACTIVE" = "1" ]; then
        printf '\n%b\n' "${BLUE}${BOLD}╭─ 安装配置 · 监听范围 · 端口 · 鉴权密码${NC}"
        if [ -z "$_MOSS_HOST_PRESET" ]; then
            printf '%b\n' "  ${BOLD}1) 选择 Web 服务监听范围：${NC}"
            printf '%b\n' "     ${CYAN}[1]${NC} 仅本机访问  ${DIM}(127.0.0.1 — 更安全，适合本机或 SSH 端口转发)${NC}"
            printf '%b\n' "     ${CYAN}[2]${NC} 全网卡监听  ${DIM}(0.0.0.0   — 允许局域网/远程访问，非本机需输入鉴权密码)${NC}"
            read -p "     请选择监听方式 [1/2，默认 2]: " _host_choice || _host_choice="2"
            case "${_host_choice:-2}" in
                1|local|localhost|127.0.0.1) BIND_HOST="127.0.0.1" ;;
                *) BIND_HOST="0.0.0.0" ;;
            esac
        fi
        if [ -z "$_MOSS_PORT_PRESET" ]; then
            read -p "  2) 监听端口 [${PORT}]: " _port_choice || _port_choice=""
            if [ -n "$_port_choice" ]; then
                if [[ "$_port_choice" =~ ^[0-9]+$ ]] && [ "$_port_choice" -ge 1 ] && [ "$_port_choice" -le 65535 ]; then
                    PORT="$_port_choice"
                else
                    warn "无效端口 '$_port_choice'，沿用默认端口 ${PORT}"
                fi
            fi
        fi
        if [ -z "${MOSS_ACCESS_TOKEN:-}" ] \
           && [ "${MOSS_ACCESS_GATE:-on}" != "off" ] \
           && [ "${MOSS_ACCESS_GATE:-on}" != "0" ] \
           && [ "${MOSS_ACCESS_GATE:-on}" != "false" ]; then
            printf '%b\n' "  ${BOLD}3) 设置访问鉴权密码 (Access Token)：${NC}"
            if [ -s "$MOSS_HOME/access_token" ]; then
                printf '%b\n' "     ${CYAN}[1]${NC} 保留当前已有密码  ${DIM}(${MOSS_HOME}/access_token)${NC}"
            else
                printf '%b\n' "     ${CYAN}[1]${NC} 自动生成强随机密码 ${DIM}(保存到 ${MOSS_HOME}/access_token)${NC}"
            fi
            printf '%b\n' "     ${CYAN}[2]${NC} 自定义鉴权密码    ${DIM}(由你手动设定，后续远程访问时输入)${NC}"
            read -p "     请选择鉴权方式 [1/2，默认 1]: " _tok_choice || _tok_choice="1"
            if [ "${_tok_choice:-1}" = "2" ]; then
                while true; do
                    read -rp "     请输入自定义鉴权密码（输入 q 改为自动生成）: " _custom_token || _custom_token=""
                    _custom_token="$(printf '%s' "$_custom_token" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
                    if [ "$_custom_token" = "q" ] || [ "$_custom_token" = "Q" ]; then
                        info "已切换为自动生成/保留默认鉴权密码"
                        break
                    fi
                    if [ -z "$_custom_token" ]; then
                        warn "鉴权密码不能为空，请重新输入（或输入 q 改为自动生成）"
                        continue
                    fi
                    if [ "${#_custom_token}" -lt 6 ]; then
                        warn "自定义鉴权密码长度小于 6 位，安全性较低（已按你的输入保存，可随时编辑 ${MOSS_HOME}/access_token 修改）"
                    fi
                    if _write_access_token "$_custom_token"; then
                        ok "已保存自定义鉴权密码到 ${MOSS_HOME}/access_token (0600)"
                        break
                    else
                        warn "鉴权密码包含非法字符，请重新输入"
                    fi
                done
                unset _custom_token
            fi
        fi
        ok "安装配置已确认：监听 ${BIND_HOST}:${PORT}"
    fi

    export MOSS_HOST="$BIND_HOST"
    export MOSS_PORT="$PORT"
    if [ -f "$MOSS_HOME/env.sh" ]; then
        "$APP_PYTHON" - "$MOSS_HOME/env.sh" "$BIND_HOST" "$PORT" <<'PYENV' 2>/dev/null || true
import re, sys
path, host, port = sys.argv[1], sys.argv[2], sys.argv[3]
text = open(path, encoding="utf-8").read()
text = re.sub(r"^export MOSS_HOST=.*\n?", "", text, flags=re.M)
text = re.sub(r"^export MOSS_PORT=.*\n?", "", text, flags=re.M)
if text and not text.endswith("\n"):
    text += "\n"
text += f"export MOSS_HOST='{host}'\nexport MOSS_PORT='{port}'\n"
open(path, "w", encoding="utf-8").write(text)
PYENV
    fi
}

_preflight_checks
_prompt_service_config

# ─── Step 2: Install MOSS ───────────────────────────────────────────────

_ui_step 2 4 "安装 MOSS 与 Python 依赖"
cd "$PROJECT_DIR"

# Ensure tmux is available (only touch package manager when tmux is actually missing)
_install_deps_if_needed() {
    if ! command -v tmux &>/dev/null; then
        info "未检测到 tmux，尝试自动安装..."
        if command -v apt-get &>/dev/null; then
            _run_logged "apt-get update" apt-get update -qq || true
            _run_logged "apt-get install tmux" apt-get install -y tmux || true
        elif command -v yum &>/dev/null; then
            _run_logged "yum install tmux" yum install -y tmux || true
        elif command -v brew &>/dev/null; then
            _run_logged "brew install tmux" brew install tmux || true
        fi
        if ! command -v tmux &>/dev/null; then
            warn "tmux 未安装成功（可能缺少 root 权限）；会话管理依赖 tmux，请手动安装：apt install tmux / brew install tmux"
        else
            ok "tmux 已安装 ($(tmux -V 2>/dev/null))"
        fi
    fi
}

_install_moss_into_python() {
    local target_py="$1"
    (
        export no_proxy=""
        export http_proxy="${HTTP_PROXY:-$SHARED_HTTP_PROXY_DEFAULT}"
        export https_proxy="${HTTP_PROXY:-$SHARED_HTTP_PROXY_DEFAULT}"
        cd "$PROJECT_DIR"
        # Ensure pip is available if uv isn't
        if ! "$target_py" -m pip --version >/dev/null 2>&1; then
            _run_logged "ensurepip ($target_py)" "$target_py" -m ensurepip --default-pip || true
        fi
        # Upgrade ancient pip (<22) best-effort so PEP 660 & modern wheels work smoothly
        if "$target_py" -m pip --version >/dev/null 2>&1; then
            local pver pmaj
            pver="$("$target_py" -m pip --version 2>/dev/null | awk '{print $2}')"
            pmaj="$(printf '%s' "$pver" | cut -d. -f1)"
            if [ "${pmaj:-0}" -lt 22 ]; then
                info "检测到较旧 pip v${pver}，尝试升级 pip/setuptools/wheel..."
                _run_logged "upgrade pip/setuptools" "$target_py" -m pip install --upgrade pip setuptools wheel || true
            fi
        fi
        # Attempt 1: standard editable install (uses pyproject.toml or setup.py shim)
        if "$target_py" -m pip --version >/dev/null 2>&1; then
            if _run_logged "pip install -e . ($target_py)" "$target_py" -m pip install -e .; then
                return 0
            fi
            warn "标准 pip install -e . 失败，尝试 --no-build-isolation 兼容模式..."
            if _run_logged "pip install --no-build-isolation -e . ($target_py)" "$target_py" -m pip install --no-build-isolation -e .; then
                return 0
            fi
        fi
        # Attempt 2: uv pip install fallback
        if command -v uv >/dev/null 2>&1; then
            info "尝试使用 uv pip 安装..."
            if _run_logged "uv pip install -e . ($target_py)" uv pip install --python "$target_py" -e .; then
                return 0
            fi
        fi
        return 1
    )
}

_missing_before=""
if ! _missing_before="$(_check_moss_imports "$APP_PYTHON")"; then
    info "检测到缺失组件，开始安装 MOSS 及依赖..."
    _log_note "Missing imports before install ($APP_PYTHON): $_missing_before"

    # Check if system Python is externally managed (PEP 668) — need a venv
    _needs_venv=0
    if "$APP_PYTHON" -c "import sysconfig, os; os.path.isfile(sysconfig.get_path('stdlib') + '/EXTERNALLY-MANAGED') or exit(1)" 2>/dev/null; then
        _needs_venv=1
    fi

    if [ "$_needs_venv" = "1" ]; then
        _venv_dir="$MOSS_HOME/venv"
        if [ ! -x "$_venv_dir/bin/python" ]; then
            info "系统 Python 受 PEP 668 管控，正在创建独立虚拟环境 $_venv_dir..."
            if ! _run_logged "python -m venv $_venv_dir" "$APP_PYTHON" -m venv "$_venv_dir"; then
                if command -v uv >/dev/null 2>&1; then
                    info "python -m venv 不可用，改用 uv venv 创建虚拟环境..."
                    _run_logged "uv venv $_venv_dir" uv venv --clear --python "$APP_PYTHON" "$_venv_dir"
                else
                    _ui_diag_box "虚拟环境创建失败" \
                        "系统 Python 启用了 EXTERNALLY-MANAGED，但缺少 python3-venv 模块且未安装 uv" \
                        "请先执行：sudo apt-get install -y python3-venv（或安装 uv），然后重新运行 bash scripts/bootstrap.sh"
                    exit 1
                fi
            fi
        fi
        APP_PYTHON="$_venv_dir/bin/python"
        ok "已切换到独立虚拟环境: $_venv_dir"
    fi

    _install_moss_into_python "$APP_PYTHON" || true

    # Last resort before giving up: retry inside a private venv. A dpkg-managed
    # interpreter (/bin/python3.x, no PEP 668 marker but shipping RECORD-less
    # packages like PyJWT) makes the system install above abort; a venv sees
    # none of those and is also the interpreter watchdog/restart expect.
    if ! _check_moss_imports "$APP_PYTHON" >/dev/null; then
        _venv_dir="$MOSS_HOME/venv"
        if [ "$APP_PYTHON" != "$_venv_dir/bin/python" ]; then
            warn "在 $APP_PYTHON 中安装未完成，自动切到独立虚拟环境 $_venv_dir 重试..."
            if [ ! -x "$_venv_dir/bin/python" ]; then
                if command -v uv >/dev/null 2>&1; then
                    _run_logged "uv venv fallback" uv venv --clear --python "$APP_PYTHON" "$_venv_dir" || true
                fi
                if [ ! -x "$_venv_dir/bin/python" ]; then
                    _run_logged "python -m venv fallback" "$APP_PYTHON" -m venv --clear "$_venv_dir" || true
                fi
            fi
            if [ -x "$_venv_dir/bin/python" ]; then
                _install_moss_into_python "$_venv_dir/bin/python" || true
                if _check_moss_imports "$_venv_dir/bin/python" >/dev/null; then
                    APP_PYTHON="$_venv_dir/bin/python"
                    ok "独立虚拟环境安装成功: $_venv_dir"
                fi
            fi
        fi
    fi

    _missing_after=""
    if ! _missing_after="$(_check_moss_imports "$APP_PYTHON")"; then
        _diag="$(_diagnose_install_log "$MOSS_INSTALL_LOG")"
        _cause="${_diag%%|*}"
        _hint="${_diag#*|}"
        err "以下必需模块仍未就绪："
        printf '%s\n' "$_missing_after" | sed 's/^/      - /' >&2
        _ui_diag_box "MOSS Python 依赖安装失败" "$_cause" "$_hint"
        exit 1
    fi
fi

_moss_ver="$("$APP_PYTHON" -c 'import importlib.metadata as m; print(m.version("moss"))' 2>/dev/null || echo "editable")"
_ui_check ok "MOSS Package" "v${_moss_ver} (${APP_PYTHON})"
_ui_check ok "Core Imports" "moss · fastapi · uvicorn · httpx · websockets · mcp · cryptography · yaml"

# ─── TUI multi-select widget ─────────────────────────────────────────────────
# Usage: _multiselect result_var "prompt" "opt1" "opt2" ...
# Sets result_var to space-separated indices (0-based) of selected items.
_multiselect() {
    local _result_var="$1"; shift
    local _prompt="$1"; shift
    local -a _options=("$@")
    local _count=${#_options[@]}
    local -a _selected=()
    local _cursor=0
    local _ms_rendered=0
    local i

    # Fallback to numbered input if /dev/tty is not available
    if ! [ -t 0 ] || ! [ -e /dev/tty ]; then
        _multiselect_fallback "$_result_var" "$_prompt" "${_options[@]}"
        return
    fi

    # Optional: pre-check every item (opt-in via _MS_PRECHECK_ALL=1, e.g. harness
    # selection wants "all on by default"). Default stays all-off for reconfigure.
    local _ms_init=0; [ "${_MS_PRECHECK_ALL:-0}" = "1" ] && _ms_init=1
    for ((i=0; i<_count; i++)); do _selected[$i]=$_ms_init; done

    # Flush /dev/tty
    while IFS= read -rsn1 -t 0.01 _discard < /dev/tty 2>/dev/null; do :; done

    # Save terminal & enter raw mode on /dev/tty
    local _saved_tty
    _saved_tty=$(stty -g < /dev/tty 2>/dev/null)
    stty raw -echo < /dev/tty 2>/dev/null
    printf '\e[?25l' >&2

    _ms_render() {
        if [ "$_ms_rendered" = "1" ]; then printf "\e[%dA" $((_count + 2)) >&2; fi
        _ms_rendered=1
        printf "\e[2K  \e[0;36m%s\e[0m \e[1;33m(↑↓ move, space multi-select, enter confirm)\e[0m\r\n" "$_prompt" >&2
        for ((i=0; i<_count; i++)); do
            local prefix="  " check="○" color="\e[0m"
            if [ $i -eq $_cursor ]; then prefix="\e[0;36m❯\e[0m "; color="\e[0;36m"; fi
            if [ "${_selected[$i]}" = "1" ]; then check="\e[0;32m●\e[0m"; fi
            printf "\e[2K${prefix}${check} ${color}%s\e[0m\r\n" "${_options[$i]}" >&2
        done
        printf "\e[2K\r\n" >&2
    }

    _ms_render

    while true; do
        local _c=""
        # Read single byte from /dev/tty with NUL delimiter (captures ALL chars including \r \n)
        IFS= read -rsn1 -d '' _c < /dev/tty || true

        # Detect Enter: in raw mode, Enter = \r (0x0d). read -d '' captures it.
        if [ -z "$_c" ] || [ "$_c" = $'\r' ] || [ "$_c" = $'\n' ]; then
            # If nothing selected, auto-select item at cursor (quick-select UX)
            local _has_any=0
            for ((i=0; i<_count; i++)); do
                if [ "${_selected[$i]}" = "1" ]; then _has_any=1; break; fi
            done
            if [ "$_has_any" = "0" ]; then
                _selected[$_cursor]=1
            fi
            break
        fi

        case "$_c" in
            ' ') # Space — toggle
                if [ "${_selected[$_cursor]}" = "0" ]; then _selected[$_cursor]=1
                else _selected[$_cursor]=0; fi
                ;;
            $'\x1b') # ESC — arrow key sequence
                local _c2="" _c3=""
                IFS= read -rsn1 -d '' -t 0.2 _c2 < /dev/tty || true
                IFS= read -rsn1 -d '' -t 0.2 _c3 < /dev/tty || true
                if [ "$_c2" = "[" ]; then
                    case "$_c3" in
                        A) if [ $_cursor -gt 0 ]; then _cursor=$((_cursor - 1)); fi ;;
                        B) if [ $_cursor -lt $((_count - 1)) ]; then _cursor=$((_cursor + 1)); fi ;;
                    esac
                fi
                ;;
            $'\x03') break ;; # Ctrl-C
        esac
        _ms_render
    done

    printf '\e[?25h' >&2
    stty "$_saved_tty" < /dev/tty 2>/dev/null
    # Flush trailing bytes (some terminals send \r\n for Enter; we consumed \r, \n lingers)
    while IFS= read -rsn1 -t 0.05 _discard < /dev/tty 2>/dev/null; do :; done

    local _result=""
    for ((i=0; i<_count; i++)); do
        if [ "${_selected[$i]}" = "1" ]; then _result="${_result} $i"; fi
    done
    eval "$_result_var='${_result# }'"
}

# Fallback: simple numbered input for non-TUI environments
_multiselect_fallback() {
    local _result_var="$1"; shift
    local _prompt="$1"; shift
    local -a _options=("$@")
    local _count=${#_options[@]}
    local i

    echo "" >&2
    echo "  $_prompt" >&2
    echo "" >&2
    for ((i=0; i<_count; i++)); do
        printf "  [%d] %s\n" $((i + 1)) "${_options[$i]}" >&2
    done
    echo "" >&2
    local _input=""
    read -p "  Enter numbers to change (e.g. 1,3) or empty to skip: " _input
    _input="${_input//[^0-9,]/}"

    local _result=""
    for ((i=0; i<_count; i++)); do
        if [[ ",$_input," == *",$((i + 1)),"* ]]; then
            _result="${_result} $i"
        fi
    done
    eval "$_result_var='${_result# }'"
}

# ─── Config sync helpers ──────────────────────────────────────────────────────
CODEX_CONFIG="$CODEX_HOME/config.toml"

_sync_claude_settings() {
    # Update bootstrap-scoped Claude settings env and key helper after reconfigure
    local base_url="${1:-}" api_key="${2:-}"
    local settings_file="$CLAUDE_CONFIG_DIR/settings.json"
    # Owner-dimension key helper. MUST match agent_secrets.set_owner_config
    # (which writes api_key_helper.sh in the same owner home); otherwise a
    # bootstrap re-run and the web login fight over settings.json.apiKeyHelper,
    # leaving two key files with only one referenced.
    local key_helper="$CLAUDE_CONFIG_DIR/api_key_helper.sh"
    [ -d "$CLAUDE_CONFIG_DIR" ] || mkdir -p "$CLAUDE_CONFIG_DIR"
    # Update key helper
    if [ -n "$api_key" ]; then
        printf 'echo "%s"\n' "$api_key" > "$key_helper"
        chmod 700 "$key_helper"
    fi
    # Claude Code appends /v1/messages itself; base must not end in /v1.
    base_url="${base_url%/v1}"; base_url="${base_url%/v1/}"
    # Update ANTHROPIC_BASE_URL in settings.json
    if [ -n "$base_url" ] && [ -f "$settings_file" ]; then
        $APP_PYTHON -c "
import json, sys
f = '$settings_file'
d = json.load(open(f))
d.setdefault('env', {})['ANTHROPIC_BASE_URL'] = '$base_url'
json.dump(d, open(f, 'w'), indent=2)
" 2>/dev/null || true
    fi
}

_sync_codex_config() {
    # Rewrite bootstrap-scoped Codex config via setup_codex.py.
    local key="$1" value="$2"
    if [ "$key" = "base_url" ]; then
        CODEX_BASE_URL="$value" CODEX_API_KEY="${CODEX_API_KEY:-}" \
            $APP_PYTHON "$SCRIPT_DIR/setup_codex.py" --force 2>/dev/null
    elif [ -f "$CODEX_CONFIG" ] && grep -q "^${key} = " "$CODEX_CONFIG" 2>/dev/null; then
        sed -i "s|^${key} = \"[^\"]*\"|${key} = \"${value}\"|" "$CODEX_CONFIG"
    fi
}

_sync_codex_apikey() {
    local key="$1"
    mkdir -p "$CODEX_HOME"
    printf '{"OPENAI_API_KEY": "%s"}\n' "$key" > "$CODEX_HOME/auth.json"
    chmod 600 "$CODEX_HOME/auth.json"
}

# Persist one harness's base URL + SK into the encrypted store, export it for
# the rest of this run, and sync the harness-scoped config file. Collapses the
# per-harness read/set/export/sync blocks that used to be duplicated across the
# first-time and reconfigure paths. Empty base/sk are skipped, so it doubles as
# the "only update what changed" primitive.
_save_harness_secret() {
    local harness="$1" base_url="$2" sk="$3"
    local sm="$APP_PYTHON $SCRIPT_DIR/secrets_manager.py"
    case "$harness" in
        claude)
            # Claude Code appends /v1/messages itself, so its base must NOT carry
            # a /v1 suffix. codex speaks OpenAI and DOES want /v1. Strip it here
            # so callers can pass the shared $MOSS_PROVIDER_BASE_URL uniformly.
            base_url="${base_url%/v1}"
            base_url="${base_url%/v1/}"
            [ -n "$base_url" ] && { $sm set ANTHROPIC_BASE_URL "$base_url"; export ANTHROPIC_BASE_URL="$base_url"; }
            [ -n "$sk" ] && { $sm set ANTHROPIC_AUTH_TOKEN "$sk"; export ANTHROPIC_AUTH_TOKEN="$sk"; }
            _sync_claude_settings "$base_url" "$sk"
            ;;
        codex)
            [ -n "$base_url" ] && { $sm set CODEX_BASE_URL "$base_url"; export CODEX_BASE_URL="$base_url"; _sync_codex_config base_url "$base_url"; }
            [ -n "$sk" ] && { $sm set CODEX_API_KEY "$sk"; export CODEX_API_KEY="$sk"; _sync_codex_apikey "$sk"; }
            ;;
    esac
}

# ─── Step 3: Configuration & Agent CLIs ──────────────────────────────────────

_ui_step 3 4 "检测 Agent CLI 与配置"

DEFAULT_PROXY="${HTTP_PROXY:-$SHARED_HTTP_PROXY_DEFAULT}"

SECRETS_FILE="$MOSS_HOME/secrets.enc"
_USE_CUSTOM_PROVIDER=0
if [ -n "${MOSS_SK:-}" ] || [ -n "${MOSS_PROVIDER_BASE_URL:-}" ] || [ -n "${ANTHROPIC_AUTH_TOKEN:-}" ] || [ -n "${CODEX_API_KEY:-}" ] || [ "${MOSS_RECONFIGURE:-0}" = "1" ]; then
    _USE_CUSTOM_PROVIDER=1
fi

# Fresh-box interactive setup: only collect custom gateway/SK when explicitly
# running with MOSS_OWNER + MOSS_PROVIDER_BASE_URL, or MOSS_RECONFIGURE=1.
if [ -z "${MOSS_SK:-}" ] && [ -n "$MOSS_OWNER" ] && [ -n "${MOSS_PROVIDER_BASE_URL:-}" ] && [ "${MOSS_RECONFIGURE:-0}" != "1" ] && [ "$INTERACTIVE" = "1" ]; then
    printf '%s 的 API Key（sk-...，回车跳过、稍后可在 Web UI Settings 配置）: ' "${MOSS_OWNER#user:}" >&2
    read -rs _bootstrap_sk || _bootstrap_sk=""; echo "" >&2
    MOSS_SK="$(printf '%s' "$_bootstrap_sk" | tr -d '[:space:]')"
fi

# Default: native system mode — reuse the user's already-logged-in Claude/Codex/AGY/Hermes
# CLI configs without forcing any hardcoded third-party gateway URL or collecting keys.
if [ "${MOSS_RECONFIGURE:-0}" != "1" ] && [ -z "${MOSS_SK:-}" ]; then
    [ -f "$SECRETS_FILE" ] && eval "$($APP_PYTHON "$SCRIPT_DIR/secrets_manager.py" export 2>/dev/null)" || true
    _apply_proxy_defaults
    if [ -n "${MOSS_PROVIDER_BASE_URL:-}" ]; then
        ok "自定义网关: $MOSS_PROVIDER_BASE_URL（可在 Web UI Settings 中绑定 API Key）"
    else
        ok "默认配置模式: system（沿用本机已有 Claude / Codex / AGY / Hermes 登录态，无需在此填写 API Key）"
    fi
    _MOSS_SECRETS_DONE=1
fi

# Fast path: MOSS_SK given (with user-supplied MOSS_PROVIDER_BASE_URL) configures
# isolated claude/codex credentials headlessly.
if [ -n "${MOSS_SK:-}" ]; then
    _apply_proxy_defaults
    [ -n "${HTTP_PROXY:-}" ] && $APP_PYTHON "$SCRIPT_DIR/secrets_manager.py" set HTTP_PROXY "$HTTP_PROXY" >/dev/null 2>&1 || true
    _save_harness_secret claude "$MOSS_PROVIDER_BASE_URL" "$MOSS_SK"
    _save_harness_secret codex  "$MOSS_PROVIDER_BASE_URL" "$MOSS_SK"
    ok "Configured claude/codex for ${MOSS_OWNER:-shared}${MOSS_PROVIDER_BASE_URL:+ via $MOSS_PROVIDER_BASE_URL}"
    if [ -n "$_OWNER_UID" ] && [ -n "${MOSS_PROVIDER_BASE_URL:-}" ]; then
        if PYTHONPATH="$PROJECT_DIR" MOSS_HOME="$MOSS_HOME" "$APP_PYTHON" - "$_OWNER_UID" "$MOSS_SK" "$MOSS_PROVIDER_BASE_URL" <<'PYBIND' 2>/dev/null
import sys
from moss.agent_secrets import bind_owner_sk
owner, sk, base = sys.argv[1], sys.argv[2], sys.argv[3]
bound = bind_owner_sk(owner, sk, base)
sys.exit(0 if bound else 3)
PYBIND
        then ok "Bound SK to per-owner config for $_OWNER_UID (service sessions ready)"
        else warn "SK not bound — sign in via the MOSS UI Settings to enable isolated service sessions."
        fi
    fi
    _MOSS_SECRETS_DONE=1
fi

if [ "${_MOSS_SECRETS_DONE:-0}" = "1" ]; then
    true  # system mode or fast path (MOSS_SK) already handled config
elif [ -f "$SECRETS_FILE" ]; then
    eval "$($APP_PYTHON "$SCRIPT_DIR/secrets_manager.py" export 2>/dev/null)"
    _apply_proxy_defaults

    if [ "$INTERACTIVE" = "1" ]; then
        echo ""
        if [ "$CLAUDE_SETTINGS_EXISTS" = "1" ]; then
            info "$CLAUDE_CONFIG_DIR/settings.json exists — skipping Claude reconfiguration options."
            _multiselect _reconf_sel "Select items to reconfigure" \
                "Codex API Base URL" \
                "Codex API Key (SK)" \
                "HTTP Proxy"
            if [ -n "$_reconf_sel" ]; then
                _reconf_sel=$(echo "$_reconf_sel" | awk '{for(i=1;i<=NF;i++) printf "%d ", $i+2; print ""}' | sed 's/ $//')
            fi
        else
            _multiselect _reconf_sel "Select items to reconfigure" \
                "Claude API Base URL" \
                "Claude API Key (SK)" \
                "Codex API Base URL" \
                "Codex API Key (SK)" \
                "HTTP Proxy"
        fi

        if [ -z "$_reconf_sel" ]; then
            ok "No changes selected, keeping current config."
        else
            if [[ " $_reconf_sel " == *" 0 "* ]]; then
                read -p "  Claude API Base URL [${ANTHROPIC_BASE_URL:-https://api.anthropic.com}]: " input_base_url || input_base_url=""
                _save_harness_secret claude "$input_base_url" "" && [ -n "$input_base_url" ] && ok "Claude Base URL updated."
            fi
            if [[ " $_reconf_sel " == *" 1 "* ]]; then
                read -sp "  Claude API Key (sk-...): " input_sk || input_sk=""; echo ""
                _save_harness_secret claude "" "$input_sk" && [ -n "$input_sk" ] && ok "Claude API Key updated."
            fi
            if [[ " $_reconf_sel " == *" 2 "* ]]; then
                read -p "  Codex API Base URL [${CODEX_BASE_URL:-https://api.openai.com/v1}]: " input_codex_base_url || input_codex_base_url=""
                _save_harness_secret codex "$input_codex_base_url" "" && [ -n "$input_codex_base_url" ] && ok "Codex Base URL updated."
            fi
            if [[ " $_reconf_sel " == *" 3 "* ]]; then
                read -sp "  Codex API Key (sk-...): " input_codex_sk || input_codex_sk=""; echo ""
                _save_harness_secret codex "" "$input_codex_sk" && [ -n "$input_codex_sk" ] && ok "Codex API Key updated."
            fi
            if [[ " $_reconf_sel " == *" 4 "* ]]; then
                read -p "  HTTP Proxy [$DEFAULT_PROXY]: " input_proxy || input_proxy=""
                input_proxy="${input_proxy:-$DEFAULT_PROXY}"
                if [ -n "$input_proxy" ]; then
                    $APP_PYTHON "$SCRIPT_DIR/secrets_manager.py" set HTTP_PROXY "$input_proxy"
                    export HTTP_PROXY="$input_proxy" http_proxy="$input_proxy" https_proxy="$input_proxy"
                    ok "HTTP Proxy updated."
                fi
            fi
        fi
    fi
else
    # Reconfigure first-time secret setup (only reached when MOSS_RECONFIGURE=1)
    if [ "$INTERACTIVE" = "1" ]; then
        echo ""
        echo "  Custom API configuration (stored encrypted; leave empty to use native CLI login):"
        echo ""

        if [ "$CLAUDE_SETTINGS_EXISTS" = "1" ]; then
            info "$CLAUDE_CONFIG_DIR/settings.json exists — skipping Claude Base URL / API Key setup."
            input_base_url=""; input_sk=""
        else
            read -p "  Claude API Base URL [${MOSS_PROVIDER_BASE_URL:-https://api.anthropic.com}]: " input_base_url || input_base_url=""
            read -sp "  Claude API Key (sk-..., leave empty to skip): " input_sk || input_sk=""; echo ""
        fi
        read -p "  HTTP Proxy [$DEFAULT_PROXY]: " input_proxy || input_proxy=""

        input_proxy="${input_proxy:-$DEFAULT_PROXY}"

        if [ "$CLAUDE_SETTINGS_EXISTS" != "1" ] && [ -n "$input_sk" ]; then
            _save_harness_secret claude "${input_base_url:-${MOSS_PROVIDER_BASE_URL:-https://api.anthropic.com}}" "$input_sk"
            ok "Claude secrets saved."
        elif [ "$CLAUDE_SETTINGS_EXISTS" = "1" ]; then
            ok "Claude configuration preserved (using existing $CLAUDE_CONFIG_DIR/settings.json)."
        else
            info "Claude API key skipped (will use native CLI login)."
        fi

        [ -n "$input_proxy" ] && $APP_PYTHON "$SCRIPT_DIR/secrets_manager.py" set HTTP_PROXY "$input_proxy"
        [ -n "$input_proxy" ] && export HTTP_PROXY="$input_proxy" http_proxy="$input_proxy" https_proxy="$input_proxy"
        _apply_proxy_defaults

        echo ""
        echo "  Codex configuration (optional, leave key empty to skip):"
        read -p "  Codex API Base URL [${MOSS_PROVIDER_BASE_URL:-https://api.openai.com/v1}]: " input_codex_base_url || input_codex_base_url=""
        read -sp "  Codex API Key (sk-...): " input_codex_sk || input_codex_sk=""; echo ""
        if [ -n "$input_codex_sk" ]; then
            _save_harness_secret codex "${input_codex_base_url:-${MOSS_PROVIDER_BASE_URL:-https://api.openai.com/v1}}" "$input_codex_sk"
            ok "Codex secrets saved."
        else
            info "Codex API key skipped."
        fi
    fi
fi

# Ensure tmux is available now that proxy settings are loaded
_install_deps_if_needed

# ─── Detect existing Agent CLIs BEFORE offering any install ──────────────────
_refresh_tool_env
[ -s "$NVM_DIR/nvm.sh" ] && source "$NVM_DIR/nvm.sh" 2>/dev/null || true
if [ -d "$NVM_DIR/versions/node" ]; then
    export PATH="$NVM_DIR/versions/node/$(ls "$NVM_DIR/versions/node/" 2>/dev/null | tail -1)/bin:$PATH" 2>/dev/null
fi
export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:$PATH"

_detect_claude_bin() {
    local cand
    for cand in \
        "$MOSS_TOOL_HOME/npm-global/bin/claude" \
        "$(command -v claude 2>/dev/null || true)" \
        "$HOME/.local/bin/claude" \
        "$HOME/.npm-global/bin/claude"; do
        [ -n "$cand" ] && [ -x "$cand" ] || continue
        if "$cand" --version >/dev/null 2>&1; then
            printf '%s' "$cand"; return 0
        fi
    done
    return 1
}

_detect_codex_bin() {
    local cand
    for cand in \
        "$(command -v codex 2>/dev/null || true)" \
        "$MOSS_TOOL_HOME/npm-global/bin/codex" \
        "$HOME/.local/bin/codex" \
        "$HOME/.npm-global/bin/codex"; do
        [ -n "$cand" ] && [ -x "$cand" ] || continue
        if "$cand" --version >/dev/null 2>&1; then
            printf '%s' "$cand"; return 0
        fi
    done
    return 1
}

_FOUND_CLAUDE_BIN="$(_detect_claude_bin || true)"
_FOUND_CODEX_BIN="$(_detect_codex_bin || true)"
_FOUND_AGY_BIN="$(command -v agy 2>/dev/null || true)"
_FOUND_HERMES_BIN="$(command -v hermes 2>/dev/null || true)"

if [ -n "$_FOUND_CLAUDE_BIN" ]; then
    _ui_check ok "Claude Code" "已安装 ($("$_FOUND_CLAUDE_BIN" --version 2>/dev/null | head -1) · $_FOUND_CLAUDE_BIN)"
else
    _ui_check info "Claude Code" "未安装"
fi
if [ -n "$_FOUND_CODEX_BIN" ]; then
    _ui_check ok "Codex CLI" "已安装 ($("$_FOUND_CODEX_BIN" --version 2>/dev/null | head -1) · $_FOUND_CODEX_BIN)"
else
    _ui_check info "Codex CLI" "未安装"
fi
if [ -n "$_FOUND_AGY_BIN" ]; then
    _ui_check ok "Antigravity" "已安装 ($_FOUND_AGY_BIN)"
else
    _ui_check info "Antigravity" "未安装（可选）"
fi
if [ -n "$_FOUND_HERMES_BIN" ]; then
    _ui_check ok "Hermes" "已安装 ($_FOUND_HERMES_BIN)"
else
    _ui_check info "Hermes" "未安装（可选）"
fi

# Only prompt to install harnesses that are ACTUALLY missing.
_MISSING_HARNESSES=()
[ -z "$_FOUND_CLAUDE_BIN" ] && _MISSING_HARNESSES+=("claude")
[ -z "$_FOUND_CODEX_BIN" ]  && _MISSING_HARNESSES+=("codex")
_HAS_ANY_CLI=0
if [ -n "$_FOUND_CLAUDE_BIN" ] || [ -n "$_FOUND_CODEX_BIN" ] || [ -n "$_FOUND_AGY_BIN" ] || [ -n "$_FOUND_HERMES_BIN" ]; then
    _HAS_ANY_CLI=1
fi

MOSS_SELECTED_HARNESSES=""
if [ -n "${MOSS_HARNESSES:-}" ]; then
    MOSS_SELECTED_HARNESSES="$(printf '%s' "$MOSS_HARNESSES" | tr ',' ' ')"
elif [ "${#_MISSING_HARNESSES[@]}" -eq 0 ]; then
    ok "本机已检测到 Claude Code 与 Codex CLI，跳过重复安装"
elif [ "$MOSS_SKIP_INSTALL" = "1" ]; then
    info "MOSS_SKIP_INSTALL=1 — 跳过安装缺失 CLI: ${_MISSING_HARNESSES[*]}"
elif [ "$INTERACTIVE" = "1" ]; then
    if [ "${#_MISSING_HARNESSES[@]}" -eq 1 ]; then
        _only_missing="${_MISSING_HARNESSES[0]}"
        read -p "  未检测到 ${_only_missing} CLI，是否现在安装？[y/N]: " _install_missing_ans || _install_missing_ans=""
        if [ "$_install_missing_ans" = "y" ] || [ "$_install_missing_ans" = "Y" ]; then
            MOSS_SELECTED_HARNESSES="$_only_missing"
        fi
    else
        # Neither claude nor codex installed: let user pick which to install (or skip if agy/hermes present)
        if [ "$_HAS_ANY_CLI" = "1" ]; then
            _MS_PRECHECK_ALL=0 _multiselect _hsel "选择需要补装的 Agent CLI（直接回车跳过）" "${_MISSING_HARNESSES[@]}"
        else
            _MS_PRECHECK_ALL=1 _multiselect _hsel "未检测到 Claude/Codex，请选择需要安装的 Agent CLI" "${_MISSING_HARNESSES[@]}"
        fi
        for _idx in $_hsel; do
            MOSS_SELECTED_HARNESSES="$MOSS_SELECTED_HARNESSES ${_MISSING_HARNESSES[$_idx]}"
        done
        MOSS_SELECTED_HARNESSES="${MOSS_SELECTED_HARNESSES# }"
    fi
else
    # Non-interactive without MOSS_SKIP_INSTALL: install only missing CLIs when none are present
    if [ "$_HAS_ANY_CLI" = "0" ]; then
        MOSS_SELECTED_HARNESSES="${_MISSING_HARNESSES[*]}"
    fi
fi
_want_harness() { case " $MOSS_SELECTED_HARNESSES " in *" $1 "*) return 0 ;; *) return 1 ;; esac; }

# ─── Step 2b: Install Claude Code CLI ─────────────────────────────────────────

# Look for an already-installed npm >= 10 anywhere sensible and, if found,
# prepend its directory to PATH so `command -v npm` picks it. Many hosts ship a
# usable Node (e.g. /usr/local/bin or a dell-pi node) even when the first npm on
# PATH is an ancient /usr/bin/npm v9 — no point nvm-installing in that case.
_find_good_npm() {
    local candidate major
    for candidate in \
        "$MOSS_TOOL_HOME/node/bin/npm" \
        "$MOSS_TOOL_HOME/npm-global/bin/npm" \
        /root/.local/dell-pi/node/bin/npm \
        /usr/local/bin/npm \
        /usr/local/lib/nodejs/bin/npm \
        "$HOME/.local/dell-pi/node/bin/npm"; do
        [ -x "$candidate" ] || continue
        major=$("$candidate" --version 2>/dev/null | cut -d. -f1)
        if [ "${major:-0}" -ge 10 ]; then
            export PATH="$(dirname "$candidate"):$PATH"
            return 0
        fi
    done
    return 1
}

_ensure_npm_available() {
    # Prefer nvm's npm over system npm (system npm v9 can't handle proxy auth)
    _refresh_tool_env
    if [ -s "$NVM_DIR/nvm.sh" ]; then
        source "$NVM_DIR/nvm.sh" 2>/dev/null
    fi
    if command -v npm &>/dev/null; then
        local _npm_major
        _npm_major=$(npm --version 2>/dev/null | cut -d. -f1)
        if [ "${_npm_major:-0}" -ge 10 ]; then
            return 0
        fi
    fi
    # First npm on PATH is too old (or missing): try to reuse an existing
    # modern npm before falling back to a network install.
    if _find_good_npm; then
        ok "Using existing npm v$(npm --version) at $(command -v npm)"
        return 0
    fi
    if command -v npm &>/dev/null; then
        info "System npm v$(npm --version) is too old for proxy auth. Downloading Node.js..."
    else
        info "npm not found. Downloading Node.js..."
    fi

    # Prefer a direct, pinned node binary tarball: it is a single self-contained
    # download and avoids nvm's flaky multi-step install. Only fall back to nvm
    # if the direct download can't land a working npm.
    if _download_node_direct && command -v npm &>/dev/null; then
        return 0
    fi

    warn "Direct node download did not yield npm. Trying nvm..."
    _install_node_via_nvm

    if ! command -v npm &>/dev/null; then
        warn "FATAL: Cannot install npm. Claude Code requires Node.js."
        warn "Manual fix: install Node.js 22+ and re-run bootstrap."
        return 1
    fi
    return 0
}

# curl that tries proxy-on first, then proxy-off (or the reverse if a proxy is
# clearly unavailable). Covers both PDC (needs auth proxy, no_proxy=* blocks all)
# and plain-internet topologies. Usage: _curl_failover <out> <url>
_curl_failover() {
    local out="$1" url="$2"
    local proxy="${HTTP_PROXY:-${http_proxy:-$SHARED_HTTP_PROXY_DEFAULT}}"
    # Attempt 1: with proxy (no_proxy emptied so the proxy is actually used).
    if [ -n "$proxy" ] && \
        http_proxy="$proxy" https_proxy="$proxy" no_proxy="" NO_PROXY="" \
        curl -fsSL --connect-timeout 15 --retry 2 "$url" -o "$out" 2>/dev/null; then
        return 0
    fi
    # Attempt 2: no proxy at all (direct egress).
    if http_proxy="" https_proxy="" HTTP_PROXY="" HTTPS_PROXY="" no_proxy="*" NO_PROXY="*" \
        curl -fsSL --connect-timeout 15 --retry 2 "$url" -o "$out" 2>/dev/null; then
        return 0
    fi
    return 1
}

# Download a pinned Node.js binary tarball into $MOSS_TOOL_HOME/node. Tries the
# official dist mirror first, then the Tsinghua mirror; each via proxy-on then
# proxy-off. Leaves a usable node/npm on PATH via _refresh_tool_env.
_download_node_direct() {
    local ver="v22.16.0"
    local node_os="linux" node_arch="x64" ext="tar.xz"
    case "$(uname -s 2>/dev/null)" in
        Darwin) node_os="darwin"; ext="tar.gz" ;;
    esac
    case "$(uname -m 2>/dev/null)" in
        aarch64|arm64) node_arch="arm64" ;;
    esac
    local tarball="node-${ver}-${node_os}-${node_arch}.${ext}"
    local dl_path="$_MOSS_TMP_DIR/moss-node-${ver}.${ext}"
    local url
    for url in \
        "https://nodejs.org/dist/${ver}/${tarball}" \
        "https://mirrors.tuna.tsinghua.edu.cn/nodejs-release/${ver}/${tarball}"; do
        info "Downloading Node ${ver} (${node_os}-${node_arch}) from ${url%%/dist*}..."
        if _curl_failover "$dl_path" "$url" && [ -s "$dl_path" ]; then
            mkdir -p "$MOSS_TOOL_HOME/node"
            local tar_flag="-xJf"
            [ "$ext" = "tar.gz" ] && tar_flag="-xzf"
            if tar "$tar_flag" "$dl_path" -C "$MOSS_TOOL_HOME/node" --strip-components=1 2>/dev/null; then
                rm -f "$dl_path"
                _refresh_tool_env
                ok "Installed Node ${ver} to $MOSS_TOOL_HOME/node"
                return 0
            fi
        fi
        rm -f "$dl_path"
    done
    return 1
}

_install_node_via_nvm() {
    # Enable proxy for external downloads (no_proxy=* may block everything)
    export no_proxy=""
    export http_proxy="${HTTP_PROXY:-$SHARED_HTTP_PROXY_DEFAULT}"
    export https_proxy="${HTTP_PROXY:-$SHARED_HTTP_PROXY_DEFAULT}"

    if [ ! -s "$NVM_DIR/nvm.sh" ]; then
        export METHOD=script
        export PROFILE=/dev/null
        curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.1/install.sh | bash
        unset PROFILE
        unset METHOD
    fi

    if [ -s "$NVM_DIR/nvm.sh" ]; then
        source "$NVM_DIR/nvm.sh"
        nvm install 25 || nvm install 22 || nvm install --lts || true
    fi

    # Restore proxy state — unset download proxies so internal calls aren't affected
    unset http_proxy https_proxy
}

_npm_install_with_proxy() {
    # Try with proxy first, then without — covers both network topologies
    local pkg="$1"
    (
        # Prefer nvm's npm (system npm v9 can't handle proxy auth in URL)
        _refresh_tool_env
        [ -s "$NVM_DIR/nvm.sh" ] && source "$NVM_DIR/nvm.sh" 2>/dev/null
        export no_proxy=""
        export NO_PROXY=""
        _proxy="${HTTP_PROXY:-${http_proxy:-$SHARED_HTTP_PROXY_DEFAULT}}"
        export http_proxy="$_proxy"
        export https_proxy="$_proxy"
        export HTTP_PROXY="$_proxy"
        export HTTPS_PROXY="$_proxy"
        npm install -g "$pkg" --prefix "$MOSS_TOOL_HOME/npm-global" --proxy "$_proxy" --https-proxy "$_proxy"
    ) && return 0

    info "Retrying $pkg install without proxy..."
    (
        _refresh_tool_env
        [ -s "$NVM_DIR/nvm.sh" ] && source "$NVM_DIR/nvm.sh" 2>/dev/null
        unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY no_proxy NO_PROXY
        npm install -g "$pkg" --prefix "$MOSS_TOOL_HOME/npm-global"
    )
}

_update_claude_code() {
    info "Updating Claude Code CLI..."
    _ensure_npm_available || true
    _npm_install_with_proxy @anthropic-ai/claude-code || true
    ok "Claude Code updated to $(claude --version 2>/dev/null || echo 'unknown')"
}

_link_shared_providers() {
    # Keep each owner's provider pools+SK on shared storage so every machine that
    # shares this checkout sees one config (no per-machine re-`add`). The first
    # machine promotes its local providers.json to the shared canonical; the rest
    # symlink to it. persist/ is gitignored, so SKs never enter git.
    local shared_dir="$PROJECT_DIR/persist/owner-providers"
    local canon="$shared_dir/$(basename "$(dirname "$CLAUDE_CONFIG_DIR")").json"
    local prov="$CLAUDE_CONFIG_DIR/providers.json"
    mkdir -p "$shared_dir" "$CLAUDE_CONFIG_DIR"
    [ -L "$prov" ] && return 0
    if [ ! -e "$canon" ] && [ -f "$prov" ]; then mv "$prov" "$canon"; fi
    [ -e "$canon" ] && ln -sfn "$canon" "$prov"
    return 0  # never let the final test's non-zero abort bootstrap under `set -e`
}

_configure_claude_settings() {
    mkdir -p "$CLAUDE_CONFIG_DIR"
    _link_shared_providers
    if [ "$CLAUDE_SETTINGS_EXISTS" = "1" ]; then
        ok "$CLAUDE_CONFIG_DIR/settings.json exists — leaving Claude configuration untouched."
        return 0
    fi
    if [ -z "${ANTHROPIC_BASE_URL:-}" ] || [ -z "${ANTHROPIC_AUTH_TOKEN:-}" ]; then
        eval "$($APP_PYTHON "$SCRIPT_DIR/secrets_manager.py" export 2>/dev/null)" 2>/dev/null || true
    fi
    if [ -z "${ANTHROPIC_BASE_URL:-}" ] && [ -n "${MOSS_PROVIDER_BASE_URL:-}" ]; then
        ANTHROPIC_BASE_URL="$MOSS_PROVIDER_BASE_URL"
        ANTHROPIC_BASE_URL="${ANTHROPIC_BASE_URL%/v1}"; ANTHROPIC_BASE_URL="${ANTHROPIC_BASE_URL%/v1/}"
    fi
    if [ -z "${ANTHROPIC_BASE_URL:-}" ] && [ -z "${ANTHROPIC_AUTH_TOKEN:-}" ]; then
        # Native system mode without custom gateway/key: do not fabricate isolated settings.json.
        return 0
    fi
    # Always write/update key helper and settings.json
    ANTHROPIC_BASE_URL="$ANTHROPIC_BASE_URL" ANTHROPIC_AUTH_TOKEN="${ANTHROPIC_AUTH_TOKEN:-}" CLAUDE_CONFIG_DIR="$CLAUDE_CONFIG_DIR" \
        $APP_PYTHON - <<'PY'
import json
import os
from pathlib import Path

claude_dir = Path(os.environ["CLAUDE_CONFIG_DIR"])
claude_dir.mkdir(parents=True, exist_ok=True)

# Always update key helper. Owner-dimension filename MUST match
# agent_secrets.set_owner_config (api_key_helper.sh, same owner home) so the
# web login and a bootstrap re-run share ONE file + one apiKeyHelper pointer.
key_helper = claude_dir / "api_key_helper.sh"
token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
if token:
    key_helper.write_text(f'echo "{token}"\n')
    key_helper.chmod(0o700)

# Merge into existing settings.json (preserve user's permissions/customizations)
settings_file = claude_dir / "settings.json"
if settings_file.is_file():
    try:
        settings = json.loads(settings_file.read_text())
    except (json.JSONDecodeError, OSError):
        settings = {}
else:
    settings = {}

# Ensure required fields
settings.setdefault("apiKeyHelper", str(key_helper))
settings.setdefault("permissions", {
    # Claude Code forbids bypassPermissions under root. Keep dontAsk but allow
    # registered MCP tools; destructive Bash remains fenced by hooks below.
    "defaultMode": "dontAsk",
    "allow": ["Bash(*)", "Read", "Edit", "Write", "Agent", "Workflow", "WebFetch", "WebSearch", "NotebookEdit", "mcp__moss__*", "mcp__obscura__*"],
    "deny": ["Bash(rm *)", "Bash(rm -rf *)", "Bash(rm -r *)"],
})
settings.setdefault("env", {})
# Claude Code >=2.1 shows a one-time "Try the new fullscreen renderer?" dialog
# whose isRelevant check is `settings.tui === undefined`. tmux panes with no
# real client attached can't dismiss it, wedging the MOSS send queue
# (check_tmux_idle never recognizes the prompt). Default to the classic
# renderer once per home; preserve any explicit prior value (including a user
# switching to fullscreen themselves). Mirrors agent_secrets._write_claude_home
# so the terminal claude-<user> path gets the same fix as MOSS-launched sessions.
settings.setdefault("tui", "default")

# Claude Code >=2.1 shows a one-time "Try the new fullscreen renderer?"
# dialog whose isRelevant check is `settings.tui === undefined`. tmux
# panes with no real client attached can't dismiss it, wedging the MOSS
# send queue (check_tmux_idle never recognizes the prompt). Default to
# the classic renderer once per home; `settings` here was loaded from the
# previous settings.json, so any explicit value (including a user switching
# to fullscreen themselves) is preserved. Mirrors agent_secrets._write_claude_home.
settings.setdefault("tui", "default")

# Point apiKeyHelper at the unified owner-home helper only when we actually
# wrote a key this run. Same absolute path agent_secrets uses, so this also
# migrates any legacy pointer (old anthropic_key.sh) onto the shared file
# without clobbering a web-bound key on a keyless re-run.
if token:
    settings["apiKeyHelper"] = str(key_helper)
base_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")
# Claude Code appends /v1/messages itself; a base ending in /v1 yields /v1/v1
# and every request 404s ("model does not exist"). Strip it defensively.
if base_url.endswith("/v1"):
    base_url = base_url[:-3]
elif base_url.endswith("/v1/"):
    base_url = base_url[:-4]
settings["env"]["ANTHROPIC_BASE_URL"] = base_url
# The persistent owner home authenticates through apiKeyHelper. Never also
# pin an old token/API key in settings.env: it would conflict with the helper
# and can override the source selected by the terminal provider launcher.
if settings.get("apiKeyHelper"):
    settings["env"].pop("ANTHROPIC_AUTH_TOKEN", None)
    settings["env"].pop("ANTHROPIC_API_KEY", None)
settings["env"].setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", 1)

# Model names are per-SK, so never hardcode them. The same gateway routes a
# different catalog per SK/upstream group: kiro serves claude-opus-4-8 and
# claude-sonnet-5, while the dotted poe-era names (claude-opus-4.8,
# claude-sonnet-4.6, claude-haiku-4.5) answer 503 "无可用渠道" there. A baked-in
# list works on the box it was written for and breaks the moment the SK or the
# machine changes, so ask the gateway what THIS key can serve and pin only
# names that actually answer.
import re as _re
import urllib.error
import urllib.request

MODEL_ENV = {
    # ANTHROPIC_MODEL is the everyday default and stays on sonnet, as it was
    # before names were discovered; opus is the tier used when a caller asks
    # for it (and opus release tiers are capacity-limited — measured 2/3 on
    # claude-opus-5 vs 3/3 on claude-opus-4-8 against this gateway).
    "ANTHROPIC_MODEL": ("sonnet", "opus"),
    "ANTHROPIC_DEFAULT_OPUS_MODEL": ("opus",),
    "ANTHROPIC_DEFAULT_SONNET_MODEL": ("sonnet",),
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": ("haiku",),
    "ANTHROPIC_SMALL_FAST_MODEL": ("haiku", "sonnet"),
}


def _version_key(model_id):
    nums = _re.findall(r"\d+", model_id)
    return tuple(int(n) for n in nums[:3]) or (0,)


def _bare(model_id):
    # claude-opus-4-8-kiro -> claude-opus-4-8. Bare names keep resolving across
    # SKs; the vendor-suffixed id is only used when the bare form does not.
    parts = model_id.split("-")
    while parts and not parts[-1].isdigit():
        parts.pop()
    return "-".join(parts)


def _answers(model_id):
    body = json.dumps({"model": model_id, "max_tokens": 1,
                       "messages": [{"role": "user", "content": "hi"}]}).encode()
    req = urllib.request.Request(
        base_url.rstrip("/") + "/v1/messages", data=body,
        headers={"Authorization": f"Bearer {token}", "content-type": "application/json",
                 "anthropic-version": "2023-06-01"},
    )
    try:
        urllib.request.urlopen(req, timeout=20).close()
        return True
    except Exception:
        return False


_resolved = {}
if token:
    try:
        _req = urllib.request.Request(
            base_url.rstrip("/") + "/v1/models",
            headers={"Authorization": f"Bearer {token}", "anthropic-version": "2023-06-01"},
        )
        with urllib.request.urlopen(_req, timeout=15) as _resp:
            _ids = [str(m.get("id", "")) for m in (json.load(_resp).get("data") or [])]
    except Exception:
        _ids = []
    for _family in ("opus", "sonnet", "haiku"):
        _cands = [i for i in _ids if _family in i.lower()
                  and not any(t in i.lower() for t in ("thinking", "decrypt"))]
        _tries = []
        for _c in sorted(_cands, key=_version_key, reverse=True):
            for _form in (_bare(_c), _c):
                if _form and _form not in _tries:
                    _tries.append(_form)
        for _c in _tries[:2]:
            if _answers(_c):
                _resolved[_family] = _c
                break

# Stable ebill request aliases used when /v1/models omits routed Claude models
# (some SKs can call these successfully even though the catalog only lists the
# gateway's OpenAI-compatible models). Keep all three requested tiers present:
# everyday Sonnet 5, /model Sonnet -> 5.5, and /model Opus -> 5.5.
_DEFAULT_MODEL_ENV = {
    "ANTHROPIC_MODEL": "claude-sonnet-5",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-4.5",
    "ANTHROPIC_SMALL_FAST_MODEL": "claude-haiku-4.5",
}
for _key, _prefs in MODEL_ENV.items():
    # Product defaults are deliberate and must not drift when /v1/models happens
    # to advertise an older alias. Operators can still override each key in the
    # environment for SKs whose catalog differs.
    _pick = os.environ.get(_key) or _DEFAULT_MODEL_ENV[_key]
    if _key not in settings["env"]:
        settings["env"][_key] = _pick
if not _resolved:
    import sys as _sys
    print("[moss] warn: gateway catalog omitted Claude models; using stable "
          "ebill model aliases", file=_sys.stderr)

settings["env"].setdefault("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS", 1)

settings_file.write_text(json.dumps(settings, indent=2) + "\n")
PY
    ok "Claude Code settings refreshed ($CLAUDE_CONFIG_DIR)."
}

_verify_claude_installed() {
    # Source nvm in case claude was installed there
    _refresh_tool_env
    [ -s "$NVM_DIR/nvm.sh" ] && source "$NVM_DIR/nvm.sh" 2>/dev/null

    if command -v claude &>/dev/null; then
        local ver
        ver=$(claude --version 2>/dev/null | grep -oP '[\d.]+' | head -1)
        if [ -n "$ver" ]; then
            ok "Claude Code CLI verified (v${ver})."
            return 0
        fi
    fi
    return 1
}

# Ensure nvm/node are in PATH before checking for claude/codex
_refresh_tool_env
[ -s "$NVM_DIR/nvm.sh" ] && source "$NVM_DIR/nvm.sh" 2>/dev/null
if [ -d "$NVM_DIR/versions/node" ]; then
    export PATH="$NVM_DIR/versions/node/$(ls "$NVM_DIR/versions/node/" 2>/dev/null | tail -1)/bin:$PATH" 2>/dev/null
fi

# Reuse an already-installed Claude Code CLI (PATH / npm-global / ~/.local/bin)
# unless the user explicitly asks to install a MOSS-managed copy via MOSS_FORCE_INSTALL_CLAUDE=1.
MOSS_CLAUDE_BIN="${_FOUND_CLAUDE_BIN:-$MOSS_TOOL_HOME/npm-global/bin/claude}"
if [ "${MOSS_FORCE_INSTALL_CLAUDE:-0}" = "1" ]; then
    MOSS_CLAUDE_BIN="$MOSS_TOOL_HOME/npm-global/bin/claude"
fi
_moss_claude_ok() { [ -x "$MOSS_CLAUDE_BIN" ] && "$MOSS_CLAUDE_BIN" --version >/dev/null 2>&1; }

if _moss_claude_ok && [ "${MOSS_FORCE_INSTALL_CLAUDE:-0}" != "1" ]; then
    : # already detected & reported in the Agent CLI table above
elif ! _want_harness claude; then
    : # not requested for install
elif [ "$MOSS_SKIP_INSTALL" = "1" ]; then
    info "MOSS_SKIP_INSTALL=1 — skipping Claude Code CLI install."
else
    info "Installing Claude Code CLI into $MOSS_TOOL_HOME/npm-global..."
    MOSS_CLAUDE_BIN="$MOSS_TOOL_HOME/npm-global/bin/claude"
    if ! _ensure_npm_available; then
        warn "Skipping Claude Code install — npm unavailable."
    else
        _npm_install_with_proxy @anthropic-ai/claude-code || true
        if ! _moss_claude_ok; then
            warn "First attempt failed, retrying Claude Code install..."
            _npm_install_with_proxy @anthropic-ai/claude-code || true
        fi
        if _moss_claude_ok; then
            _FOUND_CLAUDE_BIN="$MOSS_CLAUDE_BIN"
            ok "Claude Code CLI installed (v$("$MOSS_CLAUDE_BIN" --version 2>/dev/null | grep -oP '[\d.]+' | head -1))."
        else
            warn "Claude Code CLI installation failed (optional, continuing). Check $MOSS_INSTALL_LOG"
        fi
    fi
fi

if [ "$_USE_CUSTOM_PROVIDER" = "1" ]; then
    _configure_claude_settings

    # Ensure onboarding is skipped in the isolated Claude home.
    CLAUDE_ONBOARDING_FILE="$CLAUDE_CONFIG_DIR/.claude.json"
    if [ ! -f "$CLAUDE_ONBOARDING_FILE" ] || ! grep -q '"hasCompletedOnboarding"' "$CLAUDE_ONBOARDING_FILE" 2>/dev/null; then
        if [ -f "$CLAUDE_ONBOARDING_FILE" ]; then
            "$APP_PYTHON" -c "
import json,sys
with open(sys.argv[1],'r+') as f:
    d=json.load(f)
    d['hasCompletedOnboarding']=True
    d.setdefault('numStartups',1)
    d.setdefault('migrationVersion',13)
    f.seek(0);json.dump(d,f,indent=2);f.truncate()
" "$CLAUDE_ONBOARDING_FILE" 2>/dev/null || true
        else
            mkdir -p "$CLAUDE_CONFIG_DIR"
            cat > "$CLAUDE_ONBOARDING_FILE" << CJEOF
{
  "hasCompletedOnboarding": true,
  "hasSeenTasksHint": true,
  "hasSeenAutoDefaultNudge": true,
  "numStartups": 1,
  "firstStartTime": "$(date -u +%Y-%m-%dT%H:%M:%S.000Z)",
  "migrationVersion": 13
}
CJEOF
        fi
    fi
    if [ -f "$CLAUDE_ONBOARDING_FILE" ] && ! grep -q '"hasSeenAutoDefaultNudge": *true' "$CLAUDE_ONBOARDING_FILE" 2>/dev/null; then
        "$APP_PYTHON" -c "
import json,sys
with open(sys.argv[1],'r+') as f:
    d=json.load(f)
    d['hasSeenAutoDefaultNudge']=True
    f.seek(0);json.dump(d,f,indent=2);f.truncate()
" "$CLAUDE_ONBOARDING_FILE" 2>/dev/null || true
    fi
fi

# ─── Step 3c: Install Codex CLI (only if missing & requested) ────────────────

if [ -n "$_FOUND_CODEX_BIN" ]; then
    : # already detected & reported above
elif ! _want_harness codex; then
    : # not requested for install
elif [ "$MOSS_SKIP_INSTALL" = "1" ]; then
    info "MOSS_SKIP_INSTALL=1 — skipping Codex CLI install."
else
    info "Installing Codex CLI..."
    _ensure_npm_available || true
    if command -v npm &>/dev/null; then
        _npm_install_with_proxy @openai/codex || true
        if ! _detect_codex_bin >/dev/null 2>&1; then
            warn "First attempt failed, retrying Codex CLI install..."
            _npm_install_with_proxy @openai/codex || true
        fi
    fi
    _FOUND_CODEX_BIN="$(_detect_codex_bin || true)"
    if [ -n "$_FOUND_CODEX_BIN" ]; then
        ok "Codex CLI installed ($("$_FOUND_CODEX_BIN" --version 2>/dev/null | head -1))."
    else
        warn "Codex CLI installation failed (optional, continuing). Check $MOSS_INSTALL_LOG"
    fi
fi

# Write isolated Codex auth.json + config.toml ONLY when user explicitly configured
# a custom gateway/key (system mode leaves native ~/.codex untouched).
if [ "$_USE_CUSTOM_PROVIDER" = "1" ] && [ -n "$_FOUND_CODEX_BIN" ]; then
    if [ -z "${CODEX_API_KEY:-}" ]; then
        CODEX_API_KEY="$($APP_PYTHON "$SCRIPT_DIR/secrets_manager.py" show 2>/dev/null | grep '^CODEX_API_KEY=' | cut -d= -f2-)"
    fi
    if [ -n "${CODEX_BASE_URL:-${MOSS_PROVIDER_BASE_URL:-}}" ] || [ -n "${CODEX_API_KEY:-}" ]; then
        CODEX_BASE_URL="${CODEX_BASE_URL:-$MOSS_PROVIDER_BASE_URL}" CODEX_API_KEY="${CODEX_API_KEY:-}" \
            $APP_PYTHON "$SCRIPT_DIR/setup_codex.py" --force && ok "Codex config written ($CODEX_HOME)."
    fi
fi

# Reload saved secrets for the steps below (proxy, provider keys).
eval "$($APP_PYTHON "$SCRIPT_DIR/secrets_manager.py" export 2>/dev/null)" 2>/dev/null || true

# Box-wide Claude SK source switcher (moss-sk). One command flips the SK that
# EVERY running Claude session on this box uses by rewriting each owner home's
# api_key_helper.sh (sessions re-read it within the helper TTL, no restart).
# Shares the same providers.json as the per-owner claude-<user> launcher, and
# self-publishes per-owner `moss-sk-<owner>` wrappers on first use. Follow the
# `pi` convention above: symlink to the repo script, don't clobber a
# user-managed executable of the same name.
MOSS_SK_TOOL="$MOSS_TOOL_HOME/bin/moss-sk"
if [ -f "$SCRIPT_DIR/moss-sk" ]; then
    if [ ! -e "$MOSS_SK_TOOL" ] || [ -L "$MOSS_SK_TOOL" ]; then
        ln -sfn "$SCRIPT_DIR/moss-sk" "$MOSS_SK_TOOL"
        chmod +x "$SCRIPT_DIR/moss-sk" 2>/dev/null || true
        ok "Terminal 'moss-sk' points to the repo-local box-wide SK switcher"
    else
        warn "$MOSS_SK_TOOL already exists; leaving the user-managed command unchanged"
    fi
fi

# ─── Per-owner codex-<user> launcher + PATH in .bashrc ───────────────────────
#
# MOSS-created Codex sessions already run with owner-scoped CODEX_HOME via
# agent_secrets.launch_env(). Terminal users need the same isolation when they
# type `codex-<user>` directly: history, auth.json, config.toml, hooks and skills
# all stay under that owner's agent home. Keep secrets out of this wrapper;
# setup_codex.py/agent_secrets write auth.json inside CODEX_HOME. Resolve the
# executable now because the caller's old shell may not yet have MOSS's
# npm-global directory on PATH after bootstrap returns.
MOSS_CODEX_BIN="$(command -v codex 2>/dev/null || true)"
if [ -n "$MOSS_OWNER" ] && [ -x "$MOSS_CODEX_BIN" ]; then
    _owner_name="${MOSS_OWNER#user:}"
    _codex_wrapper="$MOSS_TOOL_HOME/bin/codex-${_owner_name}"
    mkdir -p "$MOSS_TOOL_HOME/bin" "$CODEX_HOME"
    {
        echo '#!/bin/bash'
        echo "# Auto-generated by MOSS bootstrap for owner ${MOSS_OWNER}."
        echo "# Official Codex CLI, isolated owner home. Secrets live in CODEX_HOME/auth.json."
        printf 'export CODEX_HOME=%q\n' "$CODEX_HOME"
        printf 'export CODEX_CONFIG_DIR=%q\n' "$CODEX_HOME"
        printf 'export CC_OWNER_USER_ID=%q\n' "$_OWNER_UID"
        printf 'export CC_OWNER_USERNAME=%q\n' "${MOSS_OWNER#user:}"
        # Refresh only this owner's private skill tree.  Do not enable the
        # legacy global sync: that would write to shared ~/.agents/skills and
        # could leak MOSS skills into another user's Codex environment.
        printf 'MOSS_SKILL_SYMLINK_DIRS=%q bash %q >/dev/null || true\n' "$CODEX_HOME/skills" "$SCRIPT_DIR/sync_skill_dirs.sh"
        echo 'catalog="$CODEX_HOME/moss-model-catalog.json"'
        echo 'if [ -f "$catalog" ]; then'
        printf '  exec %q -c "model_catalog_json=\\\"$catalog\\\"" "$@"\n' "$MOSS_CODEX_BIN"
        echo 'fi'
        printf 'exec %q "$@"\n' "$MOSS_CODEX_BIN"
    } > "$_codex_wrapper"
    chmod 700 "$_codex_wrapper"
    ok "Terminal 'codex-${_owner_name}' → official Codex CLI ($CODEX_HOME)"
elif [ -n "$MOSS_OWNER" ]; then
    warn "codex-${MOSS_OWNER#user:} launcher NOT created: Codex CLI not runnable."
    warn "Re-run bootstrap without MOSS_SKIP_INSTALL so Codex installs, then it will be created."
fi

# ─── Per-owner claude-<user> launcher + PATH in .bashrc ──────────────────────
#
# Terminal users type `claude-<user>` to get the OFFICIAL Claude Code CLI wired
# to that owner's home + ebill secrets. The bare `claude` on a Baidu box often
# resolves to ducc/baidu-cc, so we deliberately publish a distinct name. The
# wrapper pins CLAUDE_CONFIG_DIR (per-owner history + settings), the ebill base
# URL and SK, so several users on one box stay isolated.
if [ -n "$MOSS_OWNER" ] && _moss_claude_ok; then
    _owner_name="${MOSS_OWNER#user:}"
    _claude_wrapper="$MOSS_TOOL_HOME/bin/claude-${_owner_name}"
    _owner_base="${ANTHROPIC_BASE_URL:-$MOSS_PROVIDER_BASE_URL}"
    # Claude Code appends /v1/messages, so the base must not already end in /v1.
    _owner_base="${_owner_base%/v1}"; _owner_base="${_owner_base%/v1/}"
    _owner_token="${ANTHROPIC_AUTH_TOKEN:-}"
    mkdir -p "$MOSS_TOOL_HOME/bin"
    # Install the shared multi-provider launcher (stable tool-bin location so it
    # survives repo moves) and generate a thin per-owner wrapper that points at
    # it. One `claude-<user>` command can then pick among several SK sources
    # (official Anthropic / Kiro / ebill …) — sources live in providers.json,
    # not in the shell, and picking is one keypress.
    _prov_launcher="$MOSS_TOOL_HOME/bin/claude-provider-launcher.sh"
    cp -f "$SCRIPT_DIR/claude_provider_launcher.sh" "$_prov_launcher"
    chmod 755 "$_prov_launcher"
    {
        echo '#!/bin/bash'
        echo "# Auto-generated by MOSS bootstrap for owner ${MOSS_OWNER}."
        echo "# Multi-provider launcher: pick a Claude SK source, official CLI, isolated home."
        printf 'export CLAUDE_CONFIG_DIR=%q\n' "$CLAUDE_CONFIG_DIR"
        printf 'export MOSS_CLAUDE_BIN=%q\n' "$MOSS_CLAUDE_BIN"
        printf 'export MOSS_LAUNCHER_PY=%q\n' "$APP_PYTHON"
        printf 'export MOSS_PROVIDER_BASE_URL=%q\n' "$_owner_base"
        printf 'exec bash %q "$@"\n' "$_prov_launcher"
    } > "$_claude_wrapper"
    chmod 700 "$_claude_wrapper"
    ok "Terminal 'claude-${_owner_name}' → multi-provider launcher ($CLAUDE_CONFIG_DIR)"

    # Seed providers.json with the default 'ebill' source from the entered SK.
    # Non-destructive: never clobber sources the user already added; only fill
    # the default entry's base/key when present.
    _prov_json="$CLAUDE_CONFIG_DIR/providers.json"
    # Explicit verified capability override, scoped to the seeded ebill profile.
    # Example: MOSS_CLAUDE_CONTEXT_WINDOW=1000000 bash scripts/bootstrap.sh
    ANTHROPIC_BASE_URL="$_owner_base" ANTHROPIC_AUTH_TOKEN="$_owner_token" \
      MOSS_CLAUDE_CONTEXT_WINDOW="${MOSS_CLAUDE_CONTEXT_WINDOW:-}" \
      "$APP_PYTHON" - "$_prov_json" <<'PYPROV' || warn "Claude profile configuration failed"
import json, os, sys
path = sys.argv[1]
try:
    d = json.load(open(path))
except Exception:
    d = {}
d.setdefault("profiles", {})
base = os.environ.get("ANTHROPIC_BASE_URL", "")
tok  = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
prof = d["profiles"].setdefault("ebill", {})
if base:
    prof["base_url"] = base
if tok and not prof.get("api_key"):
    prof["api_key"] = tok
prof.setdefault("model", "")
context_window = os.environ.get("MOSS_CLAUDE_CONTEXT_WINDOW", "").strip()
if context_window:
    if not context_window.isdigit() or int(context_window) <= 0:
        raise ValueError("MOSS_CLAUDE_CONTEXT_WINDOW must be a positive token count")
    prof["context_window"] = str(int(context_window))
# Preserve an existing verified override on ordinary reruns. Never infer 1M
# from a gateway hostname/model name or propagate it to another SK profile.
if not prof.get("context_window"):
    print("[moss] Claude context window not configured; for a verified 1M upstream "
          "rerun with MOSS_CLAUDE_CONTEXT_WINDOW=1000000", file=sys.stderr)
# Carry the resolved per-SK model defaults into this source. The launcher hands
# them to Claude Code as a CLI settings overlay, so a terminal opened with
# `-P <name>` gets the same models the MOSS-launched sessions use — and a
# different source can pin a different catalog without fighting settings.json.
MODEL_KEYS = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
              "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
              "ANTHROPIC_SMALL_FAST_MODEL")
try:
    _settings_env = (json.load(open(os.path.join(os.path.dirname(path), "settings.json"))).get("env") or {})
except Exception:
    _settings_env = {}
_env = prof.setdefault("env", {})
for _k in MODEL_KEYS:
    if _settings_env.get(_k):
        _env[_k] = _settings_env[_k]
if not d.get("default"):
    d["default"] = "ebill"
json.dump(d, open(path, "w"), indent=2, ensure_ascii=False)
os.chmod(path, 0o600)
PYPROV
    ok "Providers: default source 'ebill' ready; add more with 'claude-${_owner_name} add'"

    _custom_base="${MOSS_PROVIDER_BASE_URL:-}"
    _custom_base="${_custom_base%/v1}"; _custom_base="${_custom_base%/v1/}"
    if [ -n "$_custom_base" ]; then
        "$APP_PYTHON" - "$_prov_json" "$_custom_base" <<'PYNORM' || true
import json, sys
path, base = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(path))
except Exception:
    sys.exit(0)
changed = False
for prof in (d.get("profiles") or {}).values():
    b = str(prof.get("base_url") or "")
    if not b:
        prof["base_url"] = base; changed = True
if changed:
    json.dump(d, open(path, "w"), indent=2, ensure_ascii=False)
PYNORM
        if [ -x "$_prov_launcher" ]; then
            info "Probing configured provider pools for available models..."
            CLAUDE_CONFIG_DIR="$CLAUDE_CONFIG_DIR" MOSS_CLAUDE_BIN="$MOSS_CLAUDE_BIN" \
              MOSS_LAUNCHER_PY="$APP_PYTHON" MOSS_PROVIDER_BASE_URL="$_custom_base" \
              bash "$_prov_launcher" probe >/dev/null 2>&1 \
              || warn "probe skipped (pools unreachable now; run 'claude-${_owner_name} probe' later)"
        fi
    fi

elif [ -n "$MOSS_OWNER" ]; then
    # Owner is set but the launcher can't be built because Claude isn't runnable
    # yet — surface it instead of silently leaving the user without claude-<user>.
    warn "claude-${MOSS_OWNER#user:} launcher NOT created: Claude CLI not runnable (MOSS_CLAUDE_BIN=${MOSS_CLAUDE_BIN:-unset})."
    warn "Re-run bootstrap without MOSS_SKIP_INSTALL so Claude installs, then it will be created."
fi

# Make all owner launchers discoverable even when only Codex was selected.
if [ -n "$MOSS_OWNER" ]; then
    _owner_name="${MOSS_OWNER#user:}"
    _bashrc="$HOME/.bashrc"
    _marker_begin="# >>> moss owner ${_owner_name} >>>"
    _marker_end="# <<< moss owner ${_owner_name} <<<"
    $APP_PYTHON - "$_bashrc" "$_marker_begin" "$_marker_end" "$MOSS_TOOL_HOME/bin" <<'PYBASHRC'
import os, re, sys
path, begin, end, tooldir = sys.argv[1:5]
block = f"{begin}\nexport PATH={tooldir}:$PATH\n{end}\n"
try:
    text = open(path, encoding="utf-8").read()
except OSError:
    text = ""
pattern = re.escape(begin) + r".*?" + re.escape(end) + r"\n?"
text = re.sub(pattern, block, text, flags=re.S) if re.search(pattern, text, re.S) else text + ("" if not text or text.endswith("\n") else "\n") + block
tmp = path + ".moss.tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.write(text)
os.replace(tmp, path)
PYBASHRC
    ok "PATH updated in $_bashrc — run 'source $_bashrc', then claude-${_owner_name} / codex-${_owner_name}"
fi

# Owner-scoped harness homes get skills during session launch. Only create
# symlinks elsewhere when the bootstrap user explicitly configured target dirs.
bash "$SCRIPT_DIR/sync_skill_dirs.sh" || warn "Configured skill symlink sync failed"

# Legacy global sync remains opt-in for old standalone CLI setups.
if [ "${MOSS_ENABLE_GLOBAL_SKILL_SYNC:-0}" = "1" ] && [ -f "$SCRIPT_DIR/sync_codex_env.sh" ]; then
    bash "$SCRIPT_DIR/sync_codex_env.sh" || warn "Codex global skill sync failed"
fi

# Install git pre-push hook only if requested or not already present.
if [ -f "$PROJECT_DIR/scripts/hooks/pre-push" ] && [ -d "$PROJECT_DIR/.git/hooks" ]; then
    if [ "${MOSS_INSTALL_GIT_HOOKS:-0}" = "1" ] || [ ! -e "$PROJECT_DIR/.git/hooks/pre-push" ]; then
        \cp "$PROJECT_DIR/scripts/hooks/pre-push" "$PROJECT_DIR/.git/hooks/pre-push"
        chmod +x "$PROJECT_DIR/.git/hooks/pre-push"
        ok "Git pre-push hook installed"
    fi
fi

# ─── Step 4: Start MOSS & Verify ─────────────────────────────────────────────

_ui_step 4 4 "启动服务与安装自检"

_print_post_install_summary() {
    local service_state="$1"
    printf '\n'
    printf '%b\n' "${CYAN}${BOLD}╭─ MOSS 安装自检汇总 ──────────────────────────────────────────╮${NC}"
    if _check_moss_imports "$APP_PYTHON" >/dev/null 2>&1; then
        _ui_check ok "Python & MOSS" "$("$APP_PYTHON" -c 'import sys; print("v" + ".".join(map(str, sys.version_info[:3])))' 2>/dev/null) · $APP_PYTHON"
    else
        _ui_check fail "Python & MOSS" "核心导入检查未通过 ($APP_PYTHON)"
    fi
    if command -v tmux >/dev/null 2>&1; then
        _ui_check ok "tmux" "$(tmux -V 2>/dev/null)"
    else
        _ui_check warn "tmux" "未安装（会话托管需安装 tmux）"
    fi
    local cli_found=""
    if command -v claude >/dev/null 2>&1 || [ -x "$MOSS_TOOL_HOME/npm-global/bin/claude" ]; then cli_found="${cli_found}claude "; fi
    if command -v codex  >/dev/null 2>&1; then cli_found="${cli_found}codex "; fi
    if command -v agy    >/dev/null 2>&1; then cli_found="${cli_found}agy "; fi
    if command -v hermes >/dev/null 2>&1; then cli_found="${cli_found}hermes "; fi
    if [ -n "$cli_found" ]; then
        _ui_check ok "Harness CLIs" "${cli_found}"
    else
        _ui_check warn "Harness CLIs" "未检测到已安装的 Agent CLI（稍后可按需安装）"
    fi
    if [ "$BIND_HOST" = "127.0.0.1" ]; then
        _ui_check info "Listen Host" "127.0.0.1 (仅本机访问)"
    else
        _ui_check info "Listen Host" "${BIND_HOST} (允许局域网/远程访问)"
    fi
    _ui_check info "Port" "${PORT}"
    case "$service_state" in
        healthy)
            if [ "$BIND_HOST" = "127.0.0.1" ]; then
                _ui_check ok "Web Service" "http://127.0.0.1:${PORT} (健康检查通过)"
            else
                _ui_check ok "Web Service" "http://${HOST_IP}:${PORT} · 本机 http://127.0.0.1:${PORT} (健康检查通过)"
            fi
            ;;
        skipped) _ui_check info "Web Service" "已跳过启动 (MOSS_SKIP_START=1)" ;;
        failed)  _ui_check fail "Web Service" "启动未就绪，请检查日志 ${_MOSS_SERVICE_LOG}" ;;
    esac
    if [ "${MOSS_ACCESS_GATE:-on}" = "off" ] || [ "${MOSS_ACCESS_GATE:-on}" = "0" ] || [ "${MOSS_ACCESS_GATE:-on}" = "false" ]; then
        _ui_check warn "Access Token" "鉴权已关闭 (MOSS_ACCESS_GATE=${MOSS_ACCESS_GATE})"
    elif [ -n "${_MOSS_ACCESS_TOKEN:-}" ]; then
        _ui_check ok "Access Token" "${BOLD}${_MOSS_ACCESS_TOKEN}${NC}  ${DIM}(本机免鉴权，远程访问需输入)${NC}"
        _ui_check info "Token File" "${MOSS_HOME}/access_token"
    else
        _ui_check warn "Access Token" "未生成（首次启动时将自动写入 ${MOSS_HOME}/access_token）"
    fi
    _ui_check info "Install Log" "$MOSS_INSTALL_LOG"
    printf '%b\n' "${CYAN}${BOLD}╰──────────────────────────────────────────────────────────────╯${NC}"
}

# Port helpers
_find_free_port() {
    local base="$1"
    local port="$base"
    while ss -tlnp 2>/dev/null | grep -q ":${port} "; do
        port=$((port + 1))
        [ $port -gt $((base + 200)) ] && port=$base && break
    done
    echo "$port"
}

_register_port() {
    local svc=$1 p=$2
    local pfile="$MOSS_HOME/ports.json"
    mkdir -p "$MOSS_HOME"
    if [ -z "$p" ]; then return; fi
    if [ -f "$pfile" ]; then
        $APP_PYTHON -c "import json,sys; d=json.load(open(sys.argv[1])); d[sys.argv[2]]=int(sys.argv[3]); json.dump(d,open(sys.argv[1],'w'))" "$pfile" "$svc" "$p"
    else
        echo "{\"$svc\": $p}" > "$pfile"
    fi
}

_ensure_access_token() {
    # Ensure $MOSS_HOME/access_token exists (0600) and return the token without writing it to install logs.
    if [ -n "${MOSS_ACCESS_TOKEN:-}" ]; then
        _write_access_token "$MOSS_ACCESS_TOKEN" || true
    fi
    MOSS_HOME="$MOSS_HOME" PYTHONPATH="$PROJECT_DIR" "$APP_PYTHON" -c \
        "import moss.access_gate as g; print(g.load_token())" 2>/dev/null || true
}

HOST_IP="$(hostname -i 2>/dev/null | awk '{print $1}')"
[ -n "$HOST_IP" ] || HOST_IP="127.0.0.1"
PORT="${PORT:-${MOSS_PORT:-8602}}"
BIND_HOST="${BIND_HOST:-${MOSS_HOST:-0.0.0.0}}"
if [ "$BIND_HOST" = "127.0.0.1" ]; then
    DISPLAY_URL="http://127.0.0.1:${PORT}"
else
    DISPLAY_URL="http://${HOST_IP}:${PORT}"
fi

MOSS_HOST_USER="$(id -un 2>/dev/null || whoami 2>/dev/null || echo shared)"
export MOSS_DEFAULT_USER="${MOSS_DEFAULT_USER:-$MOSS_HOST_USER}"
_MOSS_SERVICE_LOG="${_MOSS_TMP_DIR}/moss_${PORT}.log"
_MOSS_ACCESS_TOKEN="$(_ensure_access_token)"

# Persist detected APP_PYTHON for watchdog/restart scripts (even when MOSS_SKIP_START=1)
mkdir -p "$MOSS_HOME"
echo "APP_PYTHON=\"$APP_PYTHON\"" > "$MOSS_HOME/app_python.sh"

# MOSS_SKIP_START=1 stops here after installs — nothing is started and no running
# service is touched. This makes an isolated/temp-dir run (throwaway MOSS_HOME)
# safe to execute on a box that already has a live MOSS on this port.
if [ "${MOSS_SKIP_START:-0}" = "1" ]; then
    _print_post_install_summary skipped
    ok "MOSS_SKIP_START=1 — install/config complete; not starting MOSS (safe for isolated runs)."
    exit 0
fi

if ss -tlnp 2>/dev/null | grep -q ":${PORT} " || lsof -iTCP:"${PORT}" -sTCP:LISTEN >/dev/null 2>&1; then
    old_pids=""
    if command -v ss >/dev/null 2>&1; then
        old_pids=$(ss -tlnp 2>/dev/null | grep ":${PORT} " | sed -nE 's/.*pid=([0-9]+).*/\1/p' | sort -u | tr '\n' ' ')
    elif command -v lsof >/dev/null 2>&1; then
        old_pids=$(lsof -tiTCP:"${PORT}" -sTCP:LISTEN 2>/dev/null | sort -u | tr '\n' ' ')
    fi
    if [ -n "$old_pids" ]; then
        warn "MOSS already running on port $PORT; restarting to load current code"
        kill $old_pids 2>/dev/null || true
        sleep 1
    fi
fi

cd "$PROJECT_DIR"
if command -v setsid >/dev/null 2>&1; then
    setsid $APP_PYTHON -m uvicorn moss.app:app --host "$BIND_HOST" --port "$PORT" \
        > "$_MOSS_SERVICE_LOG" 2>&1 < /dev/null &
else
    nohup $APP_PYTHON -m uvicorn moss.app:app --host "$BIND_HOST" --port "$PORT" \
        > "$_MOSS_SERVICE_LOG" 2>&1 < /dev/null &
fi
sleep 2
_moss_healthy=false
for _i in 1 2 3 4 5 6; do
    if curl --noproxy '*' -sf --max-time 2 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1 \
       || curl --noproxy '*' -sf --max-time 2 "http://127.0.0.1:${PORT}/api/auth/me" >/dev/null 2>&1; then
        _moss_healthy=true; break
    fi
    sleep 1
done
if [ "$_moss_healthy" = true ]; then
    ok "MOSS started: ${DISPLAY_URL} (bind: ${BIND_HOST}:${PORT}, log: ${_MOSS_SERVICE_LOG})"
else
    err "MOSS failed to start on port ${PORT}. Check ${_MOSS_SERVICE_LOG}"
    echo "  Last lines from service log:" >&2
    tail -15 "$_MOSS_SERVICE_LOG" 2>/dev/null | _redact_sensitive | sed 's/^/    /' >&2
fi

_register_port "moss" "$PORT"

# Start ttyd for Web Terminal (reverse-proxied through MOSS at /terminal/)
TTYD_BIN="$(command -v ttyd 2>/dev/null || true)"
if [ -z "$TTYD_BIN" ] && [ -x "$PROJECT_DIR/bin/ttyd" ]; then
    TTYD_BIN="$PROJECT_DIR/bin/ttyd"
fi
if [ -z "$TTYD_BIN" ] && [ "$MOSS_SKIP_INSTALL" = "1" ]; then
    warn "MOSS_SKIP_INSTALL=1 — not downloading ttyd (Web Terminal disabled unless already present)."
elif [ -z "$TTYD_BIN" ]; then
    if [ "$(uname -s 2>/dev/null)" = "Darwin" ]; then
        warn "未检测到 ttyd（macOS 请执行：brew install ttyd 以启用 Web 终端）"
    else
        _ttyd_arch="x86_64"
        case "$(uname -m 2>/dev/null)" in
            aarch64|arm64) _ttyd_arch="aarch64" ;;
        esac
        TTYD_BIN="$PROJECT_DIR/bin/ttyd"
        info "Installing ttyd (${_ttyd_arch})..."
        mkdir -p "$PROJECT_DIR/bin"
        _curl_failover "$TTYD_BIN" "https://github.com/tsl0922/ttyd/releases/download/1.7.7/ttyd.${_ttyd_arch}" || true
        chmod +x "$TTYD_BIN" 2>/dev/null || true
    fi
fi
if [ -n "$TTYD_BIN" ] && [ -x "$TTYD_BIN" ]; then
    _ttyd_ok=0
    if ss -tlnp 2>/dev/null | grep -q ":7681 " || lsof -iTCP:7681 -sTCP:LISTEN >/dev/null 2>&1; then
        if pgrep -f "ttyd .*ttyd_attach_session\.sh" >/dev/null 2>&1; then
            _ttyd_ok=1
        else
            warn "ttyd on 7681 lacks the attach wrapper — replacing stale instance"
            _stale=$(ss -tlnp 2>/dev/null | grep ":7681 " | grep -oP 'pid=\K\d+' | sort -u || true)
            [ -n "$_stale" ] && kill $_stale 2>/dev/null || true
            sleep 1
        fi
    fi
    if [ "$_ttyd_ok" = "1" ]; then
        ok "ttyd already running on port 7681"
    else
        # -t fontFamily gives the web terminal CJK fallbacks so Chinese renders
        # instead of tofu boxes (xterm.js uses whatever CJK font the browser has).
        # -t disableLeaveAlert=true prevents the browser's "Leave site?" prompt
        # when switching MOSS sessions reloads or unmounts the terminal iframe.
        nohup "$TTYD_BIN" -i 127.0.0.1 -p 7681 -b /terminal -O -W \
            -t disableLeaveAlert=true \
            -t 'fontFamily=Menlo, Monaco, Consolas, \"Noto Sans Mono CJK SC\", \"Microsoft YaHei\", \"PingFang SC\", \"WenQuanYi Micro Hei\", monospace' \
            -a "$PROJECT_DIR/scripts/ttyd_attach_session.sh" > "${_MOSS_TMP_DIR}/moss_ttyd_$(id -u).log" 2>&1 &
        ok "ttyd started on port 7681 (proxied at /terminal/)"
    fi
else
    warn "ttyd 未安装，Web 终端弹窗功能暂不可用（可稍后安装 ttyd 后重启）"
fi

# ─── Done ─────────────────────────────────────────────────────────────────────

if [ "$_moss_healthy" = true ]; then
    _print_post_install_summary healthy
else
    _print_post_install_summary failed
fi

printf '\n'
printf '%b\n' "  ${BOLD}常用命令：${NC}"
printf '%b\n' "    ${DIM}打开面板${NC}   ${DISPLAY_URL}"
printf '%b\n' "    ${DIM}查看密码${NC}   cat ${MOSS_HOME}/access_token"
printf '%b\n' "    ${DIM}健康检查${NC}   curl --noproxy '*' -fsS http://127.0.0.1:${PORT}/health"
printf '%b\n' "    ${DIM}重启服务${NC}   MOSS_HOST=${BIND_HOST} MOSS_PORT=${PORT} bash scripts/restart_moss.sh"
printf '%b\n' "    ${DIM}安全守卫${NC}   python3 scripts/install_safety.py --dry-run"
printf '%b\n' "    ${DIM}CLI 入口${NC}   export PATH=\"${MOSS_HOME}/venv/bin:\$PATH\" && moss --help"
printf '\n'
if [ "$INTERACTIVE" = "1" ]; then
    read -p "  Send MOSS to background and return shell? [Y/n]: " bg_choice || bg_choice="Y"
else
    bg_choice="Y"
fi
if [ "${bg_choice:-Y}" != "n" ] && [ "${bg_choice:-Y}" != "N" ]; then
    ok "MOSS running in background. Access at ${DISPLAY_URL}"
else
    info "Staying in foreground. Press Ctrl+C to stop."
    wait
fi
