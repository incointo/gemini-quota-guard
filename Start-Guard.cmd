@echo off
setlocal EnableExtensions
chcp 65001 >nul
title Gemini Quota Guard (127.0.0.1:18890)
set "PYTHONUTF8=1"
set "GUARD_DIR=%~dp0"
if "%GUARD_DIR:~-1%"=="\" set "GUARD_DIR=%GUARD_DIR:~0,-1%"

if not exist "%GUARD_DIR%\config.json" (
    if exist "%GUARD_DIR%\config.example.json" (
        copy /Y "%GUARD_DIR%\config.example.json" "%GUARD_DIR%\config.json" >nul
        echo [INFO] Created config.json from config.example.json
    ) else (
        echo [ERROR] Missing config.json in %GUARD_DIR%
        pause
        exit /b 1
    )
)

where python >nul 2>&1
if not errorlevel 1 (
    python "%GUARD_DIR%\guard_proxy.py"
    goto :done
)

where py >nul 2>&1
if not errorlevel 1 (
    py -3 "%GUARD_DIR%\guard_proxy.py"
    goto :done
)

echo [ERROR] Python 3 not found on PATH. Please install Python 3.10+ and retry.
pause
exit /b 1

:done
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo [ERROR] Gemini Quota Guard exited with code %RC%
    pause
)
exit /b %RC%
