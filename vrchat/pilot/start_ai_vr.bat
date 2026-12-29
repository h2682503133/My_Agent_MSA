@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

echo ============================================
echo  AI VR launcher + FBT calibration
echo ============================================

set "VRC_EXE=D:\DuanKou\Game\SteamLibrary\steamapps\common\VRChat\launch.exe"
set "OSC_ARG=--osc=9010:127.0.0.1:9011"

rem ---- 0. optional proxy bypass: system proxy 127.0.0.1:7897 may fail HTTPS ----
if /i "%~1"=="--no-proxy" (
    set "NO_PROXY=*"
    set "no_proxy=*"
    set "HTTP_PROXY="
    set "HTTPS_PROXY="
    set "ALL_PROXY="
    set "http_proxy="
    set "https_proxy="
    set "all_proxy="
    echo [0/4] proxy bypass enabled for VRChat
)

rem ---- 1. start VRChat in VR mode ----
tasklist /fi "imagename eq VRChat.exe" | find /i "VRChat.exe" >nul
if errorlevel 1 (
    echo [1/4] starting VRChat VR mode...
    start "" "%VRC_EXE%" --vr %OSC_ARG%
) else (
    echo [1/4] VRChat already running, skip launch
)

rem ---- 2. wait for OSC 9010 (max 180s) ----
echo [2/4] waiting for OSC 9010...
set /a WAIT=0
:waitosc
powershell -NoProfile -Command "if (Get-NetUDPEndpoint -LocalPort 9010 -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>&1
if not errorlevel 1 goto oscok
set /a WAIT+=3
if %WAIT% GEQ 180 (
    echo     ERROR: timeout waiting for 9010
    goto end
)
timeout /t 3 /nobreak >nul
goto waitosc
:oscok
echo     9010 bound

rem ---- 3. make sure pilot is running ----
echo [3/4] checking pilot...
powershell -NoProfile -Command "try { (Invoke-WebRequest http://127.0.0.1:5401/health -TimeoutSec 2 -UseBasicParsing) | Out-Null; exit 0 } catch { exit 1 }" >nul 2>&1
if errorlevel 1 (
    echo     pilot not running, starting...
    start "pilot" /min python -X utf8 main.py --config pilot.json
    timeout /t 8 /nobreak >nul
) else (
    echo     pilot already running
)

rem ---- 4. FBT calibration ----
echo [4/4] running FBT calibration...
python -X utf8 tools\vr_calibrate.py
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto calfail
goto end

:calfail
echo.
echo WARN: calibration failed (rc=%RC%). Common causes:
echo   - hand too far from menu (laser needs 0.4-0.5m)
echo   - menu not open (OSC not working)
echo   - world still loading

:end
echo.
echo Done. Press any key to close.
pause >nul
endlocal
