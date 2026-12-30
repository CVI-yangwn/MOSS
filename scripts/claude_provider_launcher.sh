#!/usr/bin/env bash
# Multi-provider launcher for the official Claude Code CLI.
#
# One `claude-<user>` command, several SK sources (official Anthropic, Kiro,
# ebill, …) with different base URLs / keys / pricing. Sources live in a config
# file, NOT in the user's shell — no manual `export`s. Picking a source is one
# keypress (or a saved default), and the same owner home (history + skills) is
# shared across sources.
#
# The generated per-owner wrapper bakes in these before calling this script:
#   CLAUDE_CONFIG_DIR   owner claude home (history/settings + providers.json)
#   MOSS_CLAUDE_BIN      official Claude Code CLI binary
#   MOSS_LAUNCHER_PY     python3 used to read/edit the JSON config
#
# Config: $CLAUDE_CONFIG_DIR/providers.json
#   { "default": "<name>",
#     "profiles": { "<name>": {"base_url": "...", "api_key": "...", "model": ""} } }
#
# Recommended usage:
#   claude-<user> ls                  list configured pools/sources
#   claude-<user> run <source> [args] start Claude with one source
#   claude-<user> use <source>        make a source the default for future launches
#   claude-<user>                     choose interactively when several sources exist
#
# Compatibility: `-P <source>` / `--profile <source>` is the old spelling of
# `run <source>`. A source is one EBill task-pool SK plus that pool's model IDs.
set -u

PY="${MOSS_LAUNCHER_PY:-python3}"
BIN="${MOSS_CLAUDE_BIN:-claude}"
CFG_DIR="${CLAUDE_CONFIG_DIR:?CLAUDE_CONFIG_DIR must be set by the wrapper}"
PROV="$CFG_DIR/providers.json"
# All sources share a default base URL when omitted in a profile.
DEF_BASE="${MOSS_PROVIDER_BASE_URL:-https://api.anthropic.com}"
DEF_BASE="${DEF_BASE%/v1}"; DEF_BASE="${DEF_BASE%/v1/}"

_die() { echo "claude-launcher: $*" >&2; exit 1; }

# Read a field for a profile: _field <name> <base_url|api_key|model>
_field() {
    "$PY" - "$PROV" "$1" "$2" <<'PYF' 2>/dev/null
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(1)
p = (d.get("profiles") or {}).get(sys.argv[2]) or {}
sys.stdout.write(str(p.get(sys.argv[3], "") or ""))
PYF
}
_default() { "$PY" -c "import json,sys;d=json.load(open('$PROV'));print(d.get('default') or '')" 2>/dev/null; }
_names()   { "$PY" -c "import json;d=json.load(open('$PROV'));print('\n'.join((d.get('profiles') or {}).keys()))" 2>/dev/null; }

_ensure_cfg() {
    [ -f "$PROV" ] && return 0
    mkdir -p "$CFG_DIR"
    printf '{\n  "default": "",\n  "profiles": {}\n}\n' > "$PROV"
    chmod 600 "$PROV"
}

_set_json() {  # _set_json <py-snippet operating on `d`>
    "$PY" - "$PROV" "$@" <<PYS
import json, sys
path = sys.argv[1]
try:
    d = json.load(open(path))
except Exception:
    d = {"default": "", "profiles": {}}
d.setdefault("profiles", {})
$1
json.dump(d, open(path, "w"), indent=2, ensure_ascii=False)
PYS
    chmod 600 "$PROV" 2>/dev/null || true
}

_help() {
    cat <<'EOF'
claude-<user> — 按多来源配置启动 Claude Code

这里的 source（来源）就是一组「网关 / SK + 该来源可用的模型」。
不同来源的模型名可能不同，所以切换来源时 launcher 会一起切换模型配置。

最常用：
  claude-<user>
      两级菜单选择来源和模型，然后启动。

  claude-<user> <来源> [模型]
      一条命令启动；模型可省略，使用该来源默认值。
      例：claude-alice default sonnet
          claude-alice relay opus

  claude-<user> ls
      查看已配置的来源、默认项和每项模型。

  claude-<user> use <来源>
      把 source 设为以后直接运行 claude-<user> 时的默认项；本命令不启动 Claude。
      例：claude-alice use default

模型简写：o48 / o5 / o55 / s55

管理：
  claude-<user> add
      交互添加一个 source（输入名称和 SK）。

  claude-<user> probe [池]
      探测池（或全部池）实际支持哪些模型，写入 model_options，
      让 harness 内 /model 只列出真正能用的模型。建议新增/换池后跑一次。

兼容旧写法：
  claude-<user> -P <source> [参数...]
  claude-<user> --profile <source> [参数...]
      等价于 claude-<user> run <source> [参数...]。推荐用更直观的 run。

说明：
  - run/-P 只影响这次新启动的进程。
  - use 修改终端 launcher 的默认 source，不会安全地热切正在运行的会话。
  - MOSS 网页已运行会话若要换池，应在匹配模型后 restart/resume。
EOF
}

cmd="${1:-}"
case "$cmd" in
  --help|-h|help)
    _help; exit 0 ;;
  ls)
    _ensure_cfg
    def="$(_default)"
    echo "sources ($PROV):"
    while IFS= read -r n; do
        [ -z "$n" ] && continue
        mark=" "; [ "$n" = "$def" ] && mark="*"
        _k="$(_field "$n" api_key)"; _km="(no key)"
        [ -n "$_k" ] && _km="${_k:0:10}…${_k: -4}"
        _m="$(_field "$n" model)"; [ -n "$_m" ] || _m="(沿用 settings)"
        _models="$(_field "$n" models)"
        printf '  %s %-14s default=%-24s key=%s\n' "$mark" "$n" "$_m" "$_km"
        [ -n "$_models" ] && printf '      models: %s\n' "$_models"
    done < <(_names)
    exit 0 ;;
  add)
    _ensure_cfg
    # Same gateway for every source — only name + SK are needed.
    printf 'source 名称 (如 official / kiro / 团队号): ' >&2; read -r _n </dev/tty || _n=""
    _n="$(printf '%s' "$_n" | tr -d '[:space:]')"; [ -n "$_n" ] || _die "名称不能为空"
    printf 'SK: ' >&2; read -rs _k </dev/tty || _k=""; echo "" >&2
    _k="$(printf '%s' "$_k" | tr -d '[:space:]')"; [ -n "$_k" ] || _die "SK 不能为空"
    N="$_n" B="$DEF_BASE" K="$_k" _set_json '
import os
d["profiles"][os.environ["N"]] = {"base_url": os.environ["B"], "api_key": os.environ["K"], "model": "", "context_window": "1000000"}
if not d.get("default"): d["default"] = os.environ["N"]
'
    echo "已添加 source: $_n (gateway $DEF_BASE)" >&2; exit 0 ;;
  probe)
    # Ask each pool's gateway which routed Claude IDs it actually serves, and
    # record them as model_options so /model only ever offers working models.
    _ensure_cfg
    if [ -n "${2:-}" ]; then _PL=("$2"); else mapfile -t _PL < <(_names); fi
    _candidates="claude-opus-4-8 claude-opus-5 claude-opus-5-5 claude-sonnet-5-5 claude-sonnet-5 claude-haiku-4-5 glm-5.3-flash glm-5.3 deepseek-v4.1-flash deepseek-v4-pro"
    for _p in "${_PL[@]}"; do
        [ -n "$_p" ] || continue
        if ! _names | grep -qx "$_p"; then echo "跳过未知 source: $_p" >&2; continue; fi
        _pb="$(_field "$_p" base_url)"; [ -n "$_pb" ] || _pb="$DEF_BASE"
        _pb="${_pb%/v1}"; _pb="${_pb%/v1/}"
        _pk="$(_field "$_p" api_key)"
        if [ -z "$_pk" ] && [ -x "$CFG_DIR/api_key_helper.sh" ]; then
            _pk="$("$CFG_DIR/api_key_helper.sh" 2>/dev/null | tr -d '[:space:]')"
        fi
        [ -n "$_pk" ] || { echo "[$_p] 无 SK，跳过" >&2; continue; }
        echo "探测 $_p ($_pb) ..." >&2
        _ok=""
        for _m in $_candidates; do
            _code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 25 \
                -X POST "$_pb/v1/messages" \
                --config <(printf 'header = "Authorization: Bearer %s"\n' "$_pk") \
                -H "anthropic-version: 2023-06-01" -H "content-type: application/json" \
                -d "{\"model\":\"$_m\",\"max_tokens\":4,\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}" 2>/dev/null)"
            if [ "$_code" = "200" ]; then _ok="$_ok $_m"; printf '  \342\234\223 %s\n' "$_m" >&2
            else printf '  \342\234\227 %s (http %s)\n' "$_m" "$_code" >&2; fi
        done
        _ok="$(printf '%s' "$_ok" | sed 's/^ *//')"
        if [ -z "$_ok" ]; then echo "[$_p] 没有可用模型（池可能临时不可用），保留原配置" >&2; continue; fi
        P="$_p" OK="$_ok" _set_json '
import os
ids = os.environ["OK"].split()
prof = d["profiles"].setdefault(os.environ["P"], {})
prof["model_options"] = ids
if prof.get("model") not in ids:
    prof["model"] = ids[0]
'
        echo "[$_p] model_options = $_ok" >&2
    done
    exit 0 ;;
  use)
    _ensure_cfg
    _n="${2:-}"; [ -n "$_n" ] || _die "用法: claude-<user> use <name>"
    _field "$_n" base_url >/dev/null || true
    if ! _names | grep -qx "$_n"; then _die "没有这个 source: $_n（先 add）"; fi
    N="$_n" _set_json 'import os; d["default"] = os.environ["N"]'
    echo "默认 source 设为: $_n" >&2; exit 0 ;;
  run)
    PROFILE="${2:-}"; [ -n "$PROFILE" ] || _die "用法: $(basename "$0") <池> [模型]"
    shift 2 || true ;;
  -P|--profile)
    PROFILE="${2:-}"; [ -n "$PROFILE" ] || _die "用法: $(basename "$0") <池> [模型]"
    shift 2 || true ;;
  *)
    PROFILE="" ;;
esac

_ensure_cfg
mapfile -t _NAMES < <(_names)
# Friendly direct form: `claude-alice default sonnet`. Preserve ordinary
# Claude arguments (for example `claude-alice --continue`) when argv[1] is
# not a configured pool.
if [ -z "${PROFILE:-}" ] && [ -n "$cmd" ] && _names | grep -Fxq "$cmd"; then
    PROFILE="$cmd"
    shift
fi
[ "${#_NAMES[@]}" -ge 1 ] || _die "还没有配置任何 source。先跑: $(basename "$0") add"

# Resolve which profile to use.
if [ -z "${PROFILE:-}" ]; then
    if [ "${#_NAMES[@]}" -eq 1 ]; then
        PROFILE="${_NAMES[0]}"
    else
        def="$(_default)"; [ -n "$def" ] || def="${_NAMES[0]}"
        echo "选择 Claude source (回车用默认 [$def]):" >&2
        i=1; for n in "${_NAMES[@]}"; do
            tag=""; [ "$n" = "$def" ] && tag=" (默认)"
            printf '  %d) %s%s\n' "$i" "$n" "$tag" >&2; i=$((i+1))
        done
        printf '序号: ' >&2; read -r _sel </dev/tty || _sel=""
        if [ -z "$_sel" ]; then PROFILE="$def"
        elif [ "$_sel" -ge 1 ] 2>/dev/null && [ "$_sel" -le "${#_NAMES[@]}" ]; then PROFILE="${_NAMES[$((_sel-1))]}"
        else PROFILE="$def"; fi
    fi
fi

# If no Claude args were supplied, offer the four everyday models. For direct
# syntax, turn a positional model shortcut into Claude's --model argument.
_model_choice=""
if [ "$#" -eq 0 ]; then
    echo "选择模型 (回车用池默认 [$(_field "$PROFILE" model)]):" >&2
    echo "  1) opus4.8" >&2
    echo "  2) opus5" >&2
    echo "  3) opus5.5" >&2
    echo "  4) sonnet5.5" >&2
    printf '序号: ' >&2; read -r _msel </dev/tty || _msel=""
    case "$_msel" in 1) _model_choice=opus4.8 ;; 2) _model_choice=opus5 ;; 3) _model_choice=opus5.5 ;; 4) _model_choice=sonnet5.5 ;; esac
elif [ "$#" -ge 1 ]; then
    case "$1" in
        opus4.8|opus-4.8|opus48|o48|opus5|opus-5|o5|opus5.5|opus-5.5|opus55|o55|sonnet5.5|sonnet-5.5|sonnet55|s55)
            _model_choice="$1"; shift ;;
    esac
fi
[ -n "$_model_choice" ] && set -- --model "$_model_choice" "$@"

B="$(_field "$PROFILE" base_url)"
K="$(_field "$PROFILE" api_key)"
M="$(_field "$PROFILE" model)"
CONTEXT_WINDOW="$(_field "$PROFILE" context_window)"
[ -n "$B" ] || B="$DEF_BASE"   # sources share the ebill gateway by default
# A profile may omit the key (e.g. bound later via the MOSS web login, which
# writes the owner home's api_key_helper.sh). Fall back to that so both the
# bootstrap-entered and web-bound key paths work without duplicating the SK.
if [ -z "$K" ] && [ -x "$CFG_DIR/api_key_helper.sh" ]; then
    K="$("$CFG_DIR/api_key_helper.sh" 2>/dev/null | tr -d '[:space:]')"
fi

# Claude Code appends /v1/messages itself — base must not carry a /v1 suffix.
B="${B%/v1}"; B="${B%/v1/}"
export ANTHROPIC_BASE_URL="$B"
[ -n "$K" ] && export ANTHROPIC_AUTH_TOKEN="$K"
[ -n "$M" ] && export ANTHROPIC_MODEL="$M"

# A source carries its own model defaults (env) because the gateway serves a
# different catalog per SK. Exporting them is not enough: the on-disk
# settings.json pins the same ANTHROPIC_MODEL keys and outranks the process
# env, so a `-P <source>` would silently keep the other source's models. CLI
# settings outrank user settings, so hand the choice over as a --settings
# overlay. The overlay is the full on-disk settings with this source's env
# merged in, which keeps it correct whether the CLI merges or replaces.
OVERRIDE=""
_skip_overlay=""
[ -n "${CLAUDE_LAUNCHER_NO_ENV_OVERLAY:-}" ] && _skip_overlay=1
# Only inject when the caller did not pass their own --settings. Pattern matching
# needs `case`, not `[ != ]`, which compares literal strings.
case "$*" in *--settings*) _skip_overlay=1 ;; esac
if [ -z "$_skip_overlay" ]; then
    OVERRIDE="$("$PY" - "$PROV" "$CFG_DIR/settings.json" "$PROFILE" 2>/dev/null <<'PYE'
import json, os, sys
try:
    profiles = (json.load(open(sys.argv[1])).get("profiles") or {})
except Exception:
    profiles = {}
profile = profiles.get(sys.argv[3]) or {}
env = dict(profile.get("env") or {})
context_window = str(profile.get("context_window") or "").strip()
try:
    use_1m = int(context_window) >= 1_000_000
except ValueError:
    use_1m = False
# A fresh profile may have verified window metadata but no per-source env.
# It still needs an overlay for model defaults inherited from user settings.
has_token = bool(os.environ.get("ANTHROPIC_AUTH_TOKEN"))
if not env and not use_1m and not has_token:
    sys.exit(0)
if profile.get("model"):
    env.setdefault("ANTHROPIC_MODEL", str(profile["model"]))
if use_1m:
    for key in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL"):
        value = str(env.get(key) or "")
        if value.lower().startswith(("claude-", "opus", "sonnet", "haiku")) and "[1m]" not in value.lower():
            env[key] = value + "[1m]"
try:
    settings = json.load(open(sys.argv[2]))
except Exception:
    settings = {}
settings["env"] = {**(settings.get("env") or {}), **env}

# Curate Claude Code's in-session `/model` picker for the routed model IDs this
# EBill pool is expected to expose.  `behavesAs` tells Claude Code which known
# model family/capabilities to use for gateway IDs newer than its built-in
# catalog; `model` remains the exact ID sent upstream.  This is deliberately in
# the per-launch overlay, so switching models does not switch the selected SK.
model_suffix = "[1m]" if use_1m else ""
# Per-pool catalog drives the /model picker.  A profile may list the exact
# routed IDs its EBill SK actually serves (field "model_options", populated by
# `probe`); otherwise fall back to the common EBill Claude set.  Picking a model
# the pool does not serve returns 400/503 upstream, so an accurate per-pool list
# is what keeps /model from offering dead options.
_family = {
    "claude-opus-4-8": ("claude-opus-4-8", "Opus 4.8"),
    "claude-opus-5": ("claude-opus-5", "Opus 5"),
    "claude-opus-5-5": ("claude-opus-5", "Opus 5.5"),
    "claude-sonnet-5-5": ("claude-sonnet-5", "Sonnet 5.5"),
    "claude-sonnet-5": ("claude-sonnet-5", "Sonnet 5"),
    "claude-haiku-4-5": ("claude-haiku-4-5", "Haiku 4.5"),
    "glm-5.3-flash": ("claude-sonnet-5", "GLM 5.3 Flash"),
    "glm-5.3": ("claude-sonnet-5", "GLM 5.3"),
    "deepseek-v4.1-flash": ("claude-sonnet-5", "DeepSeek V4.1 Flash"),
    "deepseek-v4-pro": ("claude-opus-5", "DeepSeek V4 Pro"),
}
_default_catalog = ["claude-opus-4-8", "claude-opus-5", "claude-opus-5-5", "claude-sonnet-5-5"]
picker = []
for item in (profile.get("model_options") or []):
    if isinstance(item, str):
        mid, lbl, fam = item.strip(), "", ""
    elif isinstance(item, dict):
        mid = str(item.get("model") or "").strip()
        lbl = str(item.get("label") or "")
        fam = str(item.get("behavesAs") or "")
    else:
        continue
    if not mid:
        continue
    d_fam, d_lbl = _family.get(mid, (mid, mid))
    picker.append((mid, lbl or d_lbl, fam or d_fam))
if not picker:
    picker = [(m, _family.get(m, (m, m))[1], _family.get(m, (m, m))[0]) for m in _default_catalog]
def _picker_opt(mid, lbl, fam):
    # Every model in a 1M pool carries the 1M capability: Claude, and the ebill
    # GLM-5.3 / DeepSeek-V4.1 families which also serve 1M. Claude Code strips the
    # [1m] suffix and tracks the 1M budget. (If a pool ever lists a genuinely
    # sub-1M model, unset context_window on that pool so nothing is tagged 1M.)
    return {
        "model": mid + model_suffix,
        "label": lbl + (" · 1M" if use_1m else ""),
        "description": "EBill routed model",
        "behavesAs": fam,
    }
settings["modelPicker"] = {
    "replaceBuiltInOptions": True,
    "options": [_picker_opt(mid, lbl, fam) for mid, lbl, fam in picker],
}
if has_token:
    # CLI settings merge over user settings. Removing the key would inherit
    # the disk helper again; an empty string explicitly disables it for this
    # launch while keeping the owner's helper configuration untouched.
    settings["apiKeyHelper"] = ""
    settings["env"]["ANTHROPIC_AUTH_TOKEN"] = os.environ["ANTHROPIC_AUTH_TOKEN"]
    settings["env"].pop("ANTHROPIC_API_KEY", None)
if use_1m:
    for key in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL"):
        value = str(settings["env"].get(key) or "")
        if value.lower().startswith(("claude-", "opus", "sonnet", "haiku")) and "[1m]" not in value.lower():
            settings["env"][key] = value + "[1m]"
path = os.path.join(os.path.dirname(sys.argv[2]) or ".",
                    ".moss-launch-settings-%s.json" % sys.argv[3].replace("/", "_"))
with open(path, "w") as fh:
    json.dump(settings, fh, indent=2)
os.chmod(path, 0o600)
sys.stdout.write(path)
PYE
)"
fi
[ -n "$OVERRIDE" ] || OVERRIDE=""

# Command-line aliases remain useful for scripted launches; interactive
# sessions expose the same four exact IDs directly through `/model`.
_ARGS=()
while [ "$#" -gt 0 ]; do
    if [ "$1" = "--model" ] && [ "$#" -ge 2 ]; then
        case "$2" in
            opus4.8|opus-4.8|opus48|o48) _model_arg="claude-opus-4-8" ;;
            opus5|opus-5|o5) _model_arg="claude-opus-5" ;;
            opus5.5|opus-5.5|opus55|o55) _model_arg="claude-opus-5-5" ;;
            sonnet5|sonnet-5) _model_arg="claude-sonnet-5" ;;
            sonnet5.5|sonnet-5.5|sonnet55|s55) _model_arg="claude-sonnet-5-5" ;;
            *) _model_arg="$2" ;;
        esac
        case "$CONTEXT_WINDOW" in
            ''|*[!0-9]*) ;;
            *)
                # [1m] is Claude Code's Claude context capability suffix. Do
                # not append it to explicit DeepSeek/other routed models.
                case "$_model_arg" in
                    claude-*|opus*|sonnet*|haiku*)
                        if [ "$CONTEXT_WINDOW" -ge 1000000 ]; then
                            case "$_model_arg" in *'[1m]'*) ;; *) _model_arg="${_model_arg}[1m]" ;; esac
                        fi
                        ;;
                esac
                ;;
        esac
        _ARGS+=("$1" "$_model_arg")
        shift 2
        continue
    fi
    _ARGS+=("$1")
    shift
done
set -- "${_ARGS[@]}"

# User-scope MCP registries can contain hundreds of tools whose schemas are
# charged to every request. MOSS sessions default to the bounded managed subset
# rendered by agent_secrets.py; users can explicitly opt back into every MCP.
if [ -z "${MOSS_CLAUDE_LOAD_ALL_USER_MCP:-}" ] && [ -f "$CFG_DIR/moss-managed-mcp.json" ]; then
    _has_mcp_override=""
    case " $* " in *" --mcp-config "*|*" --strict-mcp-config "*) _has_mcp_override=1 ;; esac
    if [ -z "$_has_mcp_override" ]; then
        set -- --strict-mcp-config --mcp-config "$CFG_DIR/moss-managed-mcp.json" "$@"
    fi
fi

echo "→ Claude source: $PROFILE ($B)" >&2
if [ -n "$OVERRIDE" ]; then
    exec "$BIN" --settings "$OVERRIDE" "$@"
fi
exec "$BIN" "$@"
