# VRChat 账号登录态快照：省掉"每次冷启动都要换登录"。
#
# 背景：VRChat 把"上次登录的账号"和加密后的凭据都放在同一个注册表键里
#       HKCU\Software\VRChat\VRChat。客户端启动时读它决定用哪个账号。
#       那两个 usr_ 的设置和 6 个 base64 加密块都在这个键下 —— 所以整键导出/导入
#       就等于"切换上次登录账号"，不用碰二进制格式，也不做任何解密。
#
# 用法：
#   # 以 AI 号登录成功后（VRChat 还在跑也可以存）
#   pwsh -File tools\account_snapshot.ps1 -Save ai
#   # 以主人号登录成功后
#   pwsh -File tools\account_snapshot.ps1 -Save owner
#   # 下次启动前（必须先关掉所有 VRChat）
#   pwsh -File tools\account_snapshot.ps1 -Use ai
#   pwsh -File tools\account_snapshot.ps1 -List
#
# 安全约定：
#   · -Use 默认拒绝在 VRChat 运行时执行（运行中导入会打乱在跑的实例），-Force 可强制；
#   · 每次 -Use 前自动把当前状态备份成 _backup-<时间>.reg，导错了能退回去；
#   · 快照是最小敏感数据（等同登录票据），别提交进仓库 —— accounts/ 已在 .gitignore。

param(
    [string]$Save = "",
    [string]$Use = "",
    [switch]$List,
    [string]$Dir = "",
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$Key = 'HKCU\Software\VRChat\VRChat'          # reg.exe 用这个写法
$KeyPs = 'HKCU:\Software\VRChat\VRChat'        # PowerShell cmdlet 要带冒号

if (-not $Dir) {
    $Dir = Join-Path (Split-Path -Parent $PSScriptRoot) 'accounts'
}
if (-not (Test-Path $Dir)) { New-Item -ItemType Directory -Path $Dir -Force | Out-Null }

function Test-VrchatRunning {
    return [bool](Get-Process VRChat -ErrorAction SilentlyContinue)
}

function Get-LastUserId {
    # VRChat 用一个 Unity 哈希后缀的键保存"上次登录用户"（值是可读的短 id）
    try {
        $item = Get-Item $KeyPs -ErrorAction Stop
        $name = $item.Property | Where-Object { $_ -like 'UserId_*' } | Select-Object -First 1
        if (-not $name) { return '' }
        $raw = (Get-ItemProperty -Path $KeyPs -Name $name).$name
        if ($raw -is [byte[]]) {
            return ([System.Text.Encoding]::UTF8.GetString($raw)).Trim([char]0).Trim()
        }
        return [string]$raw
    } catch {
        return ''
    }
}

function Show-Snapshots {
    $files = Get-ChildItem $Dir -Filter '*.reg' -ErrorAction SilentlyContinue |
             Where-Object { $_.Name -notlike '_backup-*' } | Sort-Object LastWriteTime -Descending
    if (-not $files) {
        Write-Host "还没有快照（$Dir）。先分别登录两个账号，各 -Save 一次。"
        return
    }
    Write-Host "快照目录：$Dir"
    foreach ($f in $files) {
        $metaPath = [System.IO.Path]::ChangeExtension($f.FullName, '.meta.json')
        $meta = ''
        if (Test-Path $metaPath) {
            try {
                $m = Get-Content $metaPath -Raw -Encoding UTF8 | ConvertFrom-Json
                $meta = "  userId=$($m.userId)  savedAt=$($m.savedAt)"
            } catch { }
        }
        '{0,-12} {1,8:N1} KB  {2:yyyy-MM-dd HH:mm}{3}' -f $f.BaseName, ($f.Length / 1KB), $f.LastWriteTime, $meta
    }
}

if ($List -or (-not $Save -and -not $Use)) {
    Show-Snapshots
    exit 0
}

if ($Save) {
    if ($Save -match '[\\/:*?"<>|]') { Write-Host "名字里不能有路径字符：$Save" -ForegroundColor Red; exit 1 }
    $out = Join-Path $Dir "$Save.reg"
    $userId = Get-LastUserId
    # 运行中也能导出：要的就是当前登录态
    & reg export $Key $out /y | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $out)) {
        Write-Host "导出失败（reg exit=$LASTEXITCODE）" -ForegroundColor Red
        exit 1
    }
    $meta = [ordered]@{
        name      = $Save
        savedAt   = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
        userId    = $userId
        key       = $Key
        vrchatRun = (Test-VrchatRunning)
        size      = (Get-Item $out).Length
    }
    $meta | ConvertTo-Json | Set-Content ([System.IO.Path]::ChangeExtension($out, '.meta.json')) -Encoding UTF8
    Write-Host "已保存快照：$out" -ForegroundColor Green
    Write-Host "  上次登录 userId = '$userId'（VRChat 运行中=$((Test-VrchatRunning))）"
    exit 0
}

if ($Use) {
    $src = Join-Path $Dir "$Use.reg"
    if (-not (Test-Path $src)) {
        Write-Host "没有这个快照：$src" -ForegroundColor Red
        Show-Snapshots
        exit 1
    }
    if ((Test-VrchatRunning) -and -not $Force) {
        Write-Host "VRChat 正在运行。运行中导入会打乱在跑的实例 —— 请先全部关闭，或加 -Force 强制。" -ForegroundColor Yellow
        exit 1
    }
    $stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')
    $backup = Join-Path $Dir "_backup-$stamp.reg"
    try { & reg export $Key $backup /y | Out-Null } catch { }
    $before = Get-LastUserId
    & reg import $src 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "导入失败（reg exit=$LASTEXITCODE）" -ForegroundColor Red
        exit 1
    }
    $after = Get-LastUserId
    Write-Host "已切换到快照 '$Use'" -ForegroundColor Green
    Write-Host "  userId: '$before' -> '$after'"
    Write-Host "  当前状态已备份到：$backup"
    Write-Host "  现在启动 VRChat 应该就是该账号（若无效应先确认快照是登录成功后立刻存的）。"
    exit 0
}
