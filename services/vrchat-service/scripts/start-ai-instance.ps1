# 启动 AI 的 VRChat 实例（带独立 OSC 端口）
#
# 用途：与主人的实例并存（同会话原生多开），但 OSC 端口分开，避免撞车。
#   bridge -> 9011（AI 实例监听指令）
#   bridge <- 9010（AI 实例回传参数 / avatar change）
#
# 用法：
#   powershell -File services/vrchat-service/scripts/start-ai-instance.ps1
#   powershell -File services/vrchat-service/scripts/start-ai-instance.ps1 -Width 1280 -Height 720
#   powershell -File services/vrchat-service/scripts/start-ai-instance.ps1 -Exe "D:\SteamLibrary\steamapps\common\VRChat\VRChat.exe"
#
# 说明：
#   - VRChat 的 OSC 端口参数形如：--osc=发送端口:目标IP:监听端口
#     （默认 9000:127.0.0.1:9001；这里用 9010:127.0.0.1:9011）
#   - 该参数是否生效与发行版本有关，启动后在 VRChat 里开启
#     Action Menu -> Options -> OSC -> Enabled，并用 bridge 的 /vrc/state 验证 osc_recent=true
param(
    [string]$Exe = '',
    [int]$OscOut = 9010,
    [int]$OscIn = 9011,
    [int]$Width = 960,
    [int]$Height = 540,
    [string]$HostIp = '127.0.0.1'
)

$candidates = @(
    'C:\Program Files (x86)\Steam\steamapps\common\VRChat\VRChat.exe',
    'D:\SteamLibrary\steamapps\common\VRChat\VRChat.exe',
    'E:\SteamLibrary\steamapps\common\VRChat\VRChat.exe'
)
if (-not $Exe) {
    $Exe = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $Exe -or -not (Test-Path $Exe)) {
    Write-Error '找不到 VRChat.exe，请用 -Exe 指定路径'
    exit 1
}

$vrcArgs = @(
    '-screen-width', "$Width",
    '-screen-height', "$Height",
    '-screen-fullscreen', '0',
    ("--osc={0}:{1}:{2}" -f $OscOut, $HostIp, $OscIn)
)

Write-Host "启动: $Exe"
Write-Host ("参数: " + ($vrcArgs -join ' '))
Start-Process -FilePath $Exe -ArgumentList $vrcArgs
Write-Host '已启动。请在该实例内：Action Menu -> Options -> OSC -> Enabled'
Write-Host '然后用 bridge 验证： GET http://127.0.0.1:9350/vrc/state（osc_recent 应为 true）'
