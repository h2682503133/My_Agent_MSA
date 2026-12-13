# 重启 VRChat 并确保 OSC 端口被正确绑定。
#
# 背景：强杀 VRChat 后，UDP 9000 会被"僵尸"占用约 30-60 秒；
#       这期间启动的新实例会报 "Could not Start OSC: Address already in use"，
#       于是所有 OSC 输入/tracker 都失效。本脚本会等到端口真的空出来再启动。
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File windows\vrc-pilot\tools\restart_vrchat.ps1
#   powershell -ExecutionPolicy Bypass -File windows\vrc-pilot\tools\restart_vrchat.ps1 -Vr

param(
    [switch]$Vr,                       # 加 --vr 以 VR 模式启动
    [switch]$NoVr,                     # 加 --no-vr 以桌面模式启动
    [switch]$OnlyAi,                   # 只重启持有 OSC 9000 的那只（不动主人实例）
    [string]$Launch = 'D:\DuanKou\Game\SteamLibrary\steamapps\common\VRChat\launch.exe',
    [int]$PortFreeTimeoutSec = 150,
    [int]$BootWaitSec = 55
)

$ErrorActionPreference = 'Continue'

function Get-PortOwner([int]$port) {
    $e = Get-NetUDPEndpoint -ErrorAction SilentlyContinue | Where-Object { $_.LocalPort -eq $port }
    if ($e) { return [int]$e.OwningProcess } else { return 0 }
}

Write-Host "== 1/4 关闭现有 VRChat =="
$procs = Get-Process VRChat -ErrorAction SilentlyContinue
if ($OnlyAi) {
    $aiOwner = Get-PortOwner 9000
    if ($aiOwner) {
        $procs = Get-Process -Id $aiOwner -ErrorAction SilentlyContinue
        Write-Host "  -OnlyAi：只关持有 OSC 9000 的那只 pid=$aiOwner，主人实例保持不动"
    } else {
        Write-Host "  -OnlyAi：9000 没有持有者，当作 AI 没在跑"
        $procs = $null
    }
}
if ($procs) {
    foreach ($p in $procs) {
        Write-Host "  请求关闭 pid=$($p.Id)"
        $p.CloseMainWindow() | Out-Null
    }
    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline -and (Get-Process VRChat -ErrorAction SilentlyContinue)) {
        Start-Sleep -Seconds 2
    }
    $still = Get-Process VRChat -ErrorAction SilentlyContinue
    if ($still) {
        Write-Host "  未优雅退出，强制结束 pid=$($still.Id -join ',')"
        $still | Stop-Process -Force
    }
} else {
    Write-Host "  VRChat 未运行"
}

Write-Host "== 2/4 等待 UDP 9000 释放（最多 ${PortFreeTimeoutSec}s）=="
$waited = 0
while ($waited -lt $PortFreeTimeoutSec) {
    if ((Get-PortOwner 9000) -eq 0) { break }
    Start-Sleep -Seconds 5
    $waited += 5
    Write-Host "  …已等 ${waited}s，owner=$(Get-PortOwner 9000)"
}
if ((Get-PortOwner 9000) -ne 0) {
    Write-Host "  [失败] 端口仍被占用：pid=$(Get-PortOwner 9000)" -ForegroundColor Red
    exit 1
}
Write-Host "  端口空闲（等待 ${waited}s）"

Write-Host "== 3/4 启动 VRChat =="
if (-not (Test-Path $Launch)) {
    Write-Host "  找不到 launch.exe: $Launch" -ForegroundColor Red
    exit 1
}
$argList = @()
if ($Vr) { $argList += '--vr' }
if ($NoVr) { $argList += '--no-vr' }
if ($argList.Count -gt 0) { Start-Process -FilePath $Launch -ArgumentList $argList } else { Start-Process -FilePath $Launch }
Write-Host "  已启动（参数: $($argList -join ' ')）"

Write-Host "== 4/4 等待启动并校验 OSC（${BootWaitSec}s）=="
Start-Sleep -Seconds $BootWaitSec
$p = Get-Process VRChat -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $p) { Write-Host "  [失败] VRChat 没起来" -ForegroundColor Red; exit 1 }
$owner = Get-PortOwner 9000
Write-Host "  VRChat pid=$($p.Id)  UDP9000 owner=$owner"
if ($owner -ne $p.Id) {
    Write-Host "  [失败] OSC 未绑定到新实例" -ForegroundColor Red
    exit 1
}
Write-Host "  OSC 已绑定，可以开始推 OSC/tracker" -ForegroundColor Green