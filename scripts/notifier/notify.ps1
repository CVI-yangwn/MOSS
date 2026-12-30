# MOSS 桌面通知器（Windows PowerShell 5.1+）。在你自己的电脑上运行，不需要打开网页。
#   $wc = New-Object Net.WebClient -Property @{Proxy=$null; Encoding=[Text.Encoding]::UTF8}; $wc.Headers.Add('X-MOSS-Token','<访问令牌>'); iex $wc.DownloadString('http://<服务器IP>:8866/notify.ps1')
# 通知常驻（需要点"知道了"才消失）：先执行  $env:MOSS_STICKY = '1'  再运行上面的命令
# 原理：长连接服务端的 /api/alerts，收到"会话完成 / 需要授权"就弹 Windows 通知。断线自动重试。
# 注意：依赖 Windows PowerShell 5.1（系统自带的 powershell.exe）；PowerShell 7（pwsh）不支持 Toast API。

[Console]::OutputEncoding = [Text.Encoding]::UTF8
$Base = if ($env:MOSS_URL) { $env:MOSS_URL } else { '__BASE__' }
$Token = if ($env:MOSS_TOKEN) { $env:MOSS_TOKEN } else { '__TOKEN__' } # 访问令牌：从服务器取脚本时已带上
$Sticky = ($env:MOSS_STICKY -eq '1')
$FS = [char]0x1e # 字段分隔
$NL = [string][char]0x1f # 正文里的换行

[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
# 借用 PowerShell 自己的 AppUserModelID，免注册即可弹 Toast
$AppId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'

# Toast 的 Tag 上限 64 字符：用链接的 MD5 当标签，收回时按同一个标签删
function Get-Tag([string]$Link) {
  $md5 = [Security.Cryptography.MD5]::Create()
  ([BitConverter]::ToString($md5.ComputeHash([Text.Encoding]::UTF8.GetBytes($Link))) -replace '-', '').ToLower()
}

function Remove-Toast([string]$Link) { # 你已经回到这个会话，收回它的通知
  try { [Windows.UI.Notifications.ToastNotificationManager]::History.Remove((Get-Tag $Link), 'moss', $AppId) } catch {}
}

function Show-Toast([string]$Title, [string]$Body, [string]$Link, [bool]$Soft) {
  $t = [Security.SecurityElement]::Escape($Title)
  $b = [Security.SecurityElement]::Escape($Body)
  $sticky = $Sticky -and -not $Soft
  $scenario = if ($sticky) { " scenario='reminder'" } else { '' }
  $url = if ($Link) { [Security.SecurityElement]::Escape("$Base/$Link") } else { '' }
  # 点击通知本体 = 在默认浏览器里打开这个会话
  $launch = if ($url) { " activationType='protocol' launch='$url'" } else { '' }
  $actions = if ($sticky) {
    $open = if ($url) { "<action content='打开会话' arguments='$url' activationType='protocol'/>" } else { '' }
    "<actions>$open<action content='知道了' arguments='dismiss' activationType='system'/></actions>"
  } else { '' }
  $xml = "<toast$scenario$launch><visual><binding template='ToastGeneric'><text>$t</text><text>$b</text></binding></visual>$actions</toast>"
  $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
  $doc.LoadXml($xml)
  $toast = New-Object Windows.UI.Notifications.ToastNotification $doc
  if ($Link) { $toast.Tag = Get-Tag $Link; $toast.Group = 'moss' }
  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($AppId).Show($toast)
}

Add-Type -AssemblyName System.Net.Http
Write-Host "MOSS 通知器（Windows）：$Base（Ctrl-C 退出）"
$first = $true
$down = $false
while ($true) {
  $client = $null
  try {
    $handler = New-Object System.Net.Http.HttpClientHandler
    $handler.UseProxy = $false # 内网服务不走系统代理
    $client = New-Object System.Net.Http.HttpClient($handler)
    $client.Timeout = [System.Threading.Timeout]::InfiniteTimeSpan
    $req = New-Object System.Net.Http.HttpRequestMessage([System.Net.Http.HttpMethod]::Get, "$Base/api/alerts")
    [void]$req.Headers.TryAddWithoutValidation('X-MOSS-Token', $Token)
    $resp = $client.SendAsync($req, [System.Net.Http.HttpCompletionOption]::ResponseHeadersRead).Result
    $reader = New-Object System.IO.StreamReader($resp.Content.ReadAsStreamAsync().Result, [Text.Encoding]::UTF8)
    while ($null -ne ($line = $reader.ReadLine())) { # 服务端每 25 秒发一个空行心跳，Ctrl-C 也靠它及时生效
      if (-not $line) { continue }
      $f = $line.Split($FS)
      if ($f.Count -ge 2 -and $f[0] -eq 'dismiss') { Remove-Toast $f[1]; continue }
      if ($f.Count -lt 4 -or -not $f[2]) { continue }
      $soft = $false
      if ($f[0] -eq 'hello') {
        if (-not $first) { continue } # 重连后不再重复弹"已连接"
        $first = $false
        $soft = $true
        Write-Host ("{0} 已连接" -f (Get-Date -Format HH:mm:ss))
      } else {
        Write-Host ("{0} {1}" -f (Get-Date -Format HH:mm:ss), $f[2])
      }
      $down = $false
      Show-Toast $f[2] ($f[3].Replace($NL, "`n")) $f[1] $soft
    }
  } catch {
    # 连接失败 / 被中断：落到下面的重试逻辑
  } finally {
    if ($client) { $client.Dispose() }
  }
  if (-not $down) {
    Write-Host ("{0} 连接断开或无法连接（检查网络 / 服务是否在运行），自动重试中…" -f (Get-Date -Format HH:mm:ss))
    $down = $true
  }
  Start-Sleep -Seconds 3
}
