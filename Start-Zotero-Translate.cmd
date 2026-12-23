@echo off
setlocal EnableExtensions
title Zotero PDF2zh + Gemini Quota Guard
set "GUARD_DIR=%LOCALAPPDATA%\GeminiQuotaGuard"
if not exist "%GUARD_DIR%\Start-Guard.cmd" set "GUARD_DIR=%~dp0"
if "%GUARD_DIR:~-1%"=="\" set "GUARD_DIR=%GUARD_DIR:~0,-1%"

if not defined ZOTERO_PDF2ZH_SERVER_DIR set "ZOTERO_PDF2ZH_SERVER_DIR=%USERPROFILE%\zotero-pdf2zh\server"
if not defined UV_DEFAULT_INDEX set "UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple"
set "SERVER_DIR=%ZOTERO_PDF2ZH_SERVER_DIR%"

powershell -NoProfile -Command "try { $r = Invoke-RestMethod 'http://127.0.0.1:18890/health' -TimeoutSec 2; if ($r.status -eq 'ok') { exit 0 } else { exit 1 } } catch { exit 1 }"
if not errorlevel 1 goto :guard_ready

echo [INFO] Starting Gemini Quota Guard (http://127.0.0.1:18890)...
start "Gemini Quota Guard" /min cmd.exe /c ""%GUARD_DIR%\Start-Guard.cmd""

powershell -NoProfile -Command "for ($i=0; $i -lt 15; $i++) { Start-Sleep -Milliseconds 500; try { $r = Invoke-RestMethod 'http://127.0.0.1:18890/health' -TimeoutSec 1; if ($r.status -eq 'ok') { exit 0 } } catch {} }; exit 1"
if errorlevel 1 (
    echo [WARN] Could not verify Gemini Quota Guard within 7.5s. Check the minimized window.
)

:guard_ready
echo [OK] Gemini Quota Guard: http://127.0.0.1:18890/balance
echo [INFO] Zotero PDF2zh Monitor: http://127.0.0.1:8890/

if not exist "%SERVER_DIR%\Start-Server-Windows.cmd" (
    echo [ERROR] zotero-pdf2zh server not found: %SERVER_DIR%
    echo Set ZOTERO_PDF2ZH_SERVER_DIR if installed elsewhere.
    pause
    exit /b 1
)

cd /d "%SERVER_DIR%"
call "Start-Server-Windows.cmd"
