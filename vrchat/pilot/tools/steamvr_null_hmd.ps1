# 给 SteamVR 配置“空头显”（null driver），用于无头显环境下进入 VR 模式。
#
# 用法（在 Windows PowerShell 里，普通权限即可）：
#   powershell -ExecutionPolicy Bypass -File windows\vrc-pilot\tools\steamvr_null_hmd.ps1
#   powershell -ExecutionPolicy Bypass -File windows\vrc-pilot\tools\steamvr_null_hmd.ps1 -Disable
#
# 说明：
#   - 需要先装好 SteamVR（Steam 库 → 工具 → SteamVR）；
#   - 脚本会备份原 steamvr.vrsettings，再加 driver_null 段；
#   - 之后用 vrmonitor 启动 SteamVR，VRChat 就会认为有 HMD（1280x720、90Hz 的虚拟屏）。

param(
    [switch]$Disable
)

$ErrorActionPreference = 'Stop'

$candidates = @(
    'C:\Program Files (x86)\Steam\steamapps\common\SteamVR',
    'C:\Program Files (x86)\Steam\config',
    "$env:LOCALAPPDATA\openvr",
    'D:\DuanKou\Game\SteamLibrary\steamapps\common\SteamVR',
    'E:\SteamLibrary2\steamapps\common\SteamVR'
)

$settingsPath = $null
foreach ($c in $candidates) {
    $p = Join-Path $c 'steamvr.vrsettings'
    if (Test-Path $p) { $settingsPath = $p; break }
}
if (-not $settingsPath) {
    foreach ($c in $candidates) {
        if (Test-Path $c) {
            $settingsPath = Join-Path $c 'steamvr.vrsettings'
            break
        }
    }
}
if (-not $settingsPath) {
    Write-Host "找不到 SteamVR 目录，请先安装 SteamVR（Steam 库 → 工具 → SteamVR）" -ForegroundColor Yellow
    exit 1
}

Write-Host "配置位置: $settingsPath"

# 备份
if (Test-Path $settingsPath) {
    $backup = "$settingsPath.bak-$(Get-Date -Format yyyyMMddHHmmss)"
    Copy-Item $settingsPath $backup
    Write-Host "已备份: $backup"
    $json = Get-Content $settingsPath -Raw | ConvertFrom-Json
} else {
    $json = [pscustomobject]@{}
}

function Set-Prop($obj, $name, $value) {
    if ($obj.PSObject.Properties.Name -contains $name) {
        $obj.$name = $value
    } else {
        $obj | Add-Member -NotePropertyName $name -NotePropertyValue $value
    }
}

if ($Disable) {
    if ($json.PSObject.Properties.Name -contains 'driver_null') {
        $json.PSObject.Properties.Remove('driver_null')
    }
    if ($json.PSObject.Properties.Name -contains 'steamvr') {
        Set-Prop $json.steamvr 'activateMultipleDrivers' $false
    }
    Write-Host "已移除 null 驱动配置" -ForegroundColor Green
} else {
    if ($json.PSObject.Properties.Name -notcontains 'steamvr') {
        Set-Prop $json 'steamvr' ([pscustomobject]@{})
    }
    Set-Prop $json.steamvr 'activateMultipleDrivers' $true

    $nullDriver = [pscustomobject]@{
        enable            = $true
        id                = 'null'
        serialNumber      = 'NullHMD-1'
        displayFrequency  = 90
        renderWidth       = 1280
        renderHeight      = 720
        windowX           = 0
        windowY           = 0
        windowWidth       = 960
        windowHeight      = 540
        windowVisual      = $false
    }
    if ($json.PSObject.Properties.Name -contains 'driver_null') {
        $json.driver_null = $nullDriver
    } else {
        $json | Add-Member -NotePropertyName 'driver_null' -NotePropertyValue $nullDriver
    }
    Write-Host "已启用 null HMD（1280x720 @90Hz）" -ForegroundColor Green
}

$json | ConvertTo-Json -Depth 12 | Set-Content -Path $settingsPath -Encoding UTF8
Write-Host ""
Write-Host "下一步："
Write-Host "  1) 启动 SteamVR：`"$([System.IO.Path]::GetDirectoryName($settingsPath))\bin\win64\vrmonitor.exe`""
Write-Host "  2) 等 vrserver 起来后，重启 VRChat（它会自动进 VR 模式）"
Write-Host "  3) 想还原：本脚本加 -Disable，或用 .bak-* 备份覆盖回去"
