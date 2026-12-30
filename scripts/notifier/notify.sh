#!/bin/bash
# MOSS 桌面通知器（macOS / Linux）。在你自己的电脑上运行，不需要打开网页。
#   curl -s --noproxy '*' -H 'X-MOSS-Token: <访问令牌>' http://<服务器IP>:8866/notify.sh | bash   （地址与浏览器里打开会话的一致；令牌在服务器 ~/.moss/access_token，脚本会自带它）
# 或保存后常驻：curl -s --noproxy '*' http://<服务器IP>:8866/notify.sh -o ~/moss-notify.sh && bash ~/moss-notify.sh
# 原理：长连接服务端的 /api/alerts，收到"会话完成 / 需要授权"就调系统通知。
# 连接断开（端口转发掉线、服务重启）会自动重试。
#
# 通知常驻：
#   macOS ：系统设置 → 通知 → 脚本编辑器 → 提醒样式选"提醒"；或加 MOSS_STICKY=1 改用对话框（点"知道了"才消失）
#   Linux ：加 MOSS_STICKY=1，通知用 critical 级别，多数桌面会一直留着直到关闭
#   curl -s --noproxy '*' http://<服务器IP>:8866/notify.sh | MOSS_STICKY=1 bash
# Windows 请用 notify.ps1（PowerShell）。

BASE="${MOSS_URL:-__BASE__}"
TOKEN="${MOSS_TOKEN:-__TOKEN__}"   # 访问令牌：从服务器取脚本时已带上；没有就留空
FS=$'\x1e'   # 字段分隔
NL=$'\x1f'   # 正文里的换行
STICKY="${MOSS_STICKY:-0}"
OS="$(uname -s)"
STATE="${TMPDIR:-/tmp}/moss-notify-$(id -u)"   # 每个会话一个文件，记着通知的 id / 进程，好在你回到会话时收回
mkdir -p "$STATE"
key() { printf '%s' "$1" | cksum | cut -d' ' -f1; }

notify_mac() { # title body link mode
  local title="$1" body="$2" link="$3" mode="$4"
  if [ "$STICKY" = 1 ] && [ "$mode" != soft ]; then
    # 对话框常驻到点击为止；放后台执行，不阻塞后续提醒。默认按钮是"知道了"，避免敲回车误触发跳转
    command -v afplay >/dev/null 2>&1 && afplay /System/Library/Sounds/Glass.aiff >/dev/null 2>&1 &
    osascript -e 'on run argv' \
              -e 'set r to display dialog (item 2 of argv) with title (item 1 of argv) buttons {"知道了", "打开会话"} default button "知道了" with icon note' \
              -e 'if button returned of r is "打开会话" then open location (item 3 of argv)' \
              -e 'end run' "$title" "$body" "$BASE/$link" >/dev/null 2>&1 &
    echo $! > "$STATE/$(key "$link").pid"
  elif command -v terminal-notifier >/dev/null 2>&1; then
    terminal-notifier -title "$title" -message "$body" -open "$BASE/$link" -sound Glass -group "moss-$link" >/dev/null 2>&1
  else
    # 标题和正文走 argv 传入，不拼进脚本，避免引号等字符被当成 AppleScript 代码
    osascript -e 'on run argv' \
              -e 'display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"' \
              -e 'end run' "$title" "$body" >/dev/null 2>&1
  fi
}

notify_linux() { # title body link mode
  local title="$1" body="$2" link="$3" mode="$4" urgency=normal
  if command -v notify-send >/dev/null 2>&1; then
    [ "$STICKY" = 1 ] && [ "$mode" != soft ] && urgency=critical
    has_pid=""; notify-send --help 2>&1 | grep -q -- '--print-id' && has_pid="--print-id"
    if [ -n "$link" ] && command -v xdg-open >/dev/null 2>&1 && notify-send --help 2>&1 | grep -q -- '--action'; then
      # 带"打开会话"按钮：点按钮在浏览器里打开该会话（放后台等待点击，不阻塞后续提醒）
      ( out="$STATE/$(key "$link").out"
        notify-send -a MOSS -u "$urgency" $([ "$urgency" = critical ] && echo "-t 0") $has_pid -A open=打开会话 -- "$title" "$body" >"$out" 2>/dev/null
        r=$(tail -n1 "$out" 2>/dev/null)
        [ "$r" = open ] && xdg-open "$BASE/$link" >/dev/null 2>&1 ) &
    elif [ "$urgency" = critical ]; then
      notify-send -a MOSS -u critical -t 0 -- "$title" "$body" >/dev/null 2>&1
    else
      notify-send -a MOSS -- "$title" "$body" >/dev/null 2>&1
    fi
  else
    printf '\a' # 没有 notify-send：至少响铃，内容见终端
  fi
}

dismiss() { # link：你已经回到这个会话，收回它的通知
  local link="$1" k; k="$(key "$1")"
  case "$OS" in
    Darwin)
      command -v terminal-notifier >/dev/null 2>&1 && terminal-notifier -remove "moss-$link" >/dev/null 2>&1
      if [ -f "$STATE/$k.pid" ]; then kill "$(cat "$STATE/$k.pid")" 2>/dev/null; rm -f "$STATE/$k.pid"; fi ;;
    Linux)
      # 通知 id 是 notify-send --print-id 打印的第一行；用 D-Bus 关掉它
      if [ -f "$STATE/$k.out" ]; then
        local nid; nid="$(head -n1 "$STATE/$k.out" 2>/dev/null)"
        case "$nid" in ''|*[!0-9]*) ;; *)
          command -v gdbus >/dev/null 2>&1 && gdbus call --session --dest org.freedesktop.Notifications \
            --object-path /org/freedesktop/Notifications --method org.freedesktop.Notifications.CloseNotification "$nid" >/dev/null 2>&1 ;;
        esac
        rm -f "$STATE/$k.out"
      fi ;;
  esac
}

notify() { # title body link [soft]   soft = 即使开了 STICKY 也只弹普通通知（用于"已连接"）
  case "$OS" in
    Darwin) notify_mac "$@" ;;
    Linux)  notify_linux "$@" ;;
    *)      printf '\a' ;;
  esac
}

echo "MOSS 通知器（$OS）：$BASE（Ctrl-C 退出）"
case "$OS" in
  Darwin|Linux) ;;
  *) echo "提示：当前系统（$OS）没有桌面通知支持，只会在这里打印并响铃；Windows 请改用 notify.ps1" ;;
esac
if [ "$OS" = Linux ] && ! command -v notify-send >/dev/null 2>&1; then
  echo "提示：未找到 notify-send，只会响铃。安装：apt install libnotify-bin（Debian/Ubuntu）或 dnf install libnotify（Fedora）"
fi

first=1
down=0
while true; do
  while IFS="$FS" read -r kind link title body; do
    if [ "$kind" = dismiss ]; then dismiss "$link"; continue; fi
    [ -z "$title" ] && continue
    mode=""
    if [ "$kind" = hello ]; then
      [ "$first" = 1 ] || continue   # 重连后不再重复弹"已连接"
      first=0
      mode=soft
      echo "$(date +%H:%M:%S) 已连接"
    else
      echo "$(date +%H:%M:%S) $title"
    fi
    down=0
    notify "$title" "${body//$NL/$'\n'}" "$link" "$mode"
  done < <(curl -sN --noproxy '*' --connect-timeout 5 -H "X-MOSS-Token: $TOKEN" "$BASE/api/alerts")
  if [ "$down" = 0 ]; then
    echo "$(date +%H:%M:%S) 连接断开或无法连接（检查网络 / 服务是否在运行），自动重试中…"
    down=1
  fi
  sleep 3
done
