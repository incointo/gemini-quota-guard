@echo off
setlocal EnableExtensions
chcp 65001 >nul
set "GUARD_DIR=%LOCALAPPDATA%\GeminiQuotaGuard"
if not exist "%GUARD_DIR%\Start-Guard.cmd" set "GUARD_DIR=%~dp0"
if "%GUARD_DIR:~-1%"=="\" set "GUARD_DIR=%GUARD_DIR:~0,-1%"

if not defined ZOTERO_PDF2ZH_SERVER_DIR set "ZOTERO_PDF2ZH_SERVER_DIR=%USERPROFILE%\zotero-pdf2zh\server"
set "SERVER_DIR=%ZOTERO_PDF2ZH_SERVER_DIR%"

powershell -NoProfile -Command "try { $r = Invoke-RestMethod 'http://127.0.0.1:18890/health' -TimeoutSec 2; if ($r.status -eq 'ok') { exit 0 } else { exit 1 } } catch { exit 1 }"
if "%ERRORLEVEL%"=="0" goto :guard_ready

echo 正在启动 Gemini Quota Guard (127.0.0.1:18890)...
start "Gemini Quota Guard" /min "%GUARD_DIR%\Start-Guard.cmd"

set "READY=0"
for /L %%I in (1,1,10) do (
    powershell -NoProfile -Command "Start-Sleep -Milliseconds 500; try { $r = Invoke-RestMethod 'http://127.0.0.1:18890/health' -TimeoutSec 1; if ($r.status -eq 'ok') { exit 0 } else { exit 1 } } catch { exit 1 }"
    if not errorlevel 1 (
        set "READY=1"
        goto :guard_ready
    )
)
if "%READY%"=="0" (
    echo [WARN] 未能在 5 秒内确认 Gemini Quota Guard 启动成功，请检查最小化窗口。
)

:guard_ready
echo Gemini Quota Guard 已就绪：http://127.0.0.1:18890
echo 余额查询接口：http://127.0.0.1:18890/balance

if not exist "%SERVER_DIR%\Start-Server-Windows.cmd" (
    echo [ERROR] 未找到 zotero-pdf2zh Server 目录：%SERVER_DIR%
    echo 请先解压 zotero-pdf2zh server.zip 到该目录，或设置环境变量 ZOTERO_PDF2ZH_SERVER_DIR。
    pause
    exit /b 1
)

cd /d "%SERVER_DIR%"
call "Start-Server-Windows.cmd"
