# 性能调优：降低 VRChat / GlassVR 的 GPU 负载与温度。
#
# 为什么要"先关再改"：
#   · VRChat 的设置存在注册表 PlayerPrefs，**退出时会把内存值写回**，
#     运行中改会被覆盖（改了白改）。
#   · GlassVR 应用同样在退出时把内存状态写回 settings.json
#     （还可能把 hmd port 改回 9000、trackers num 改回 0 —— 见 docs）。
#   所以本脚本在检测到它们在跑时**直接拒绝**，不做"先杀再说"。
#
# 用法：
#   pwsh -File tools\tune_perf.ps1              # 按默认值改（FPS 72 / AA 2 / 阴影 1 / GlassVR 60Hz）
#   pwsh -File tools\tune_perf.ps1 -List        # 只看当前值
#   pwsh -File tools\tune_perf.ps1 -Fps 90      # 自定义
#   pwsh -File tools\tune_perf.ps1 -DryRun      # 只打印将要改什么
#
# 生效条件：VRChat 的改动下次启动生效；GlassVR 的 refresh rate 需**重启 SteamVR**。

param(
    [int]$Fps = 72,
    [int]$Antialias = 2,
    [int]$Shadow = 1,
    [int]$GlassvrRefresh = 60,
    [switch]$List,
    [switch]$DryRun,
    [switch]$SkipGlassvr
)

$ErrorActionPreference = 'Stop'
$KeyPs = 'HKCU:\Software\VRChat\VRChat'
$Glassvr = Join-Path $env:APPDATA 'GlassVR\settings.json'

# 要改的 VRChat PlayerPrefs（按前缀找，后缀是 Unity 的哈希，可能随版本变）
$Targets = [ordered]@{
    'FPS_LIMIT'                        = $Fps
    'VRC_ADVANCED_GRAPHICS_ANTIALIASING' = $Antialias
    'SHADOW_QUALITY'                   = $Shadow
}

function Find-PrefName([string]$prefix) {
    $item = Get-Item $KeyPs -ErrorAction SilentlyContinue
    if (-not $item) { return '' }
    $hit = $item.Property | Where-Object { $_ -like "$prefix`_h*" } | Select-Object -First 1
    if (-not $hit) { $hit = $item.Property | Where-Object { $_ -eq $prefix } | Select-Object -First 1 }
    return $hit
}

function Get-Pref([string]$prefix) {
    $name = Find-PrefName $prefix
    if (-not $name) { return $null }
    return (Get-ItemProperty -Path $KeyPs -Name $name).$name
}

Write-Host "== 当前值 =="
foreach ($k in $Targets.Keys) {
    $cur = Get-Pref $k
    Write-Host ("  {0,-38} {1}" -f $k, $(if ($null -eq $cur) { '(不存在)' } else { $cur }))
}
$gr = $null
if (Test-Path $Glassvr) {
    $gr = Get-Content $Glassvr -Raw | ConvertFrom-Json
    Write-Host ("  {0,-38} {1}" -f 'GlassVR refresh rate', $gr.'refresh rate')
}

if ($List) { exit 0 }

# ── 安全检查 ────────────────────────────────────────────────
# DryRun 不写任何东西，允许在运行时跑（方便先看会改什么）
$vrchat = Get-Process VRChat -ErrorAction SilentlyContinue
if ($vrchat -and -not $DryRun) {
    Write-Host ""
    Write-Host "VRChat 正在运行（pid $($vrchat.Id -join ',')）。" -ForegroundColor Yellow
    Write-Host "它退出时会把内存里的 PlayerPrefs 写回注册表，现在改会被覆盖。" -ForegroundColor Yellow
    Write-Host "请先关闭 VRChat 再运行本脚本。" -ForegroundColor Yellow
    exit 1
}
$glassApp = Get-Process GlassVR -ErrorAction SilentlyContinue
if ($glassApp -and -not $SkipGlassvr -and -not $DryRun) {
    Write-Host ""
    Write-Host "GlassVR 应用正在运行。它退出时会把内存状态写回 settings.json" -ForegroundColor Yellow
    Write-Host "（可能把 hmd port 改回 9000、trackers num 改回 0）。" -ForegroundColor Yellow
    Write-Host "请先关闭 GlassVR 应用，或加 -SkipGlassvr 只改 VRChat。" -ForegroundColor Yellow
    exit 1
}

# ── 改 VRChat ───────────────────────────────────────────────
Write-Host ""
Write-Host "== 应用 VRChat 设置 =="
foreach ($k in $Targets.Keys) {
    $want = $Targets[$k]
    $name = Find-PrefName $k
    if (-not $name) {
        Write-Host ("  {0,-38} 未找到对应键，跳过" -f $k) -ForegroundColor DarkYellow
        continue
    }
    $cur = (Get-ItemProperty -Path $KeyPs -Name $name).$name
    if ($cur -eq $want) {
        Write-Host ("  {0,-38} {1} （已是目标值）" -f $k, $cur)
        continue
    }
    if ($DryRun) {
        Write-Host ("  {0,-38} {1} -> {2}  [DryRun]" -f $k, $cur, $want) -ForegroundColor Cyan
    } else {
        Set-ItemProperty -Path $KeyPs -Name $name -Value ([int]$want) -Type DWord
        $now = (Get-ItemProperty -Path $KeyPs -Name $name).$name
        Write-Host ("  {0,-38} {1} -> {2}" -f $k, $cur, $now) -ForegroundColor Green
    }
}

# ── 改 GlassVR ──────────────────────────────────────────────
if (-not $SkipGlassvr -and (Test-Path $Glassvr)) {
    Write-Host ""
    Write-Host "== 应用 GlassVR 设置 =="
    $cur = $gr.'refresh rate'
    if ($cur -eq $GlassvrRefresh) {
        Write-Host ("  {0,-38} {1} （已是目标值）" -f 'refresh rate', $cur)
    } elseif ($DryRun) {
        Write-Host ("  {0,-38} {1} -> {2}  [DryRun]" -f 'refresh rate', $cur, $GlassvrRefresh) -ForegroundColor Cyan
    } else {
        $bak = Join-Path (Split-Path -Parent $Glassvr) ("settings.backup-{0}.json" -f (Get-Date -Format 'yyyyMMdd-HHmmss'))
        Copy-Item $Glassvr $bak -Force
        Write-Host "  已备份原配置：$bak"
        $gr.'refresh rate' = $GlassvrRefresh
        $gr | ConvertTo-Json -Depth 10 | Set-Content $Glassvr -Encoding UTF8
        $now = (Get-Content $Glassvr -Raw | ConvertFrom-Json).'refresh rate'
        Write-Host ("  {0,-38} {1} -> {2}" -f 'refresh rate', $cur, $now) -ForegroundColor Green
    }
}

Write-Host ""
Write-Host "完成。" -ForegroundColor Green
Write-Host "  · VRChat 的改动：下次启动 VRChat 生效"
Write-Host "  · GlassVR 的 refresh rate：需要重启 SteamVR 才生效（设备与端口在启动时绑定）"
Write-Host "  · 重启前建议核对 GlassVR：trackers num=8、hmd port=9100、8 个 tracker 端口 9201-9208"
