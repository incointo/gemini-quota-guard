$ErrorActionPreference = 'Stop'

$guardDir = Join-Path $env:LOCALAPPDATA 'GeminiQuotaGuard'
if (-not (Test-Path (Join-Path $guardDir 'guard_proxy.py'))) {
    $guardDir = $PSScriptRoot
}
$logPath = Join-Path $guardDir 'launcher.log'

function Write-LauncherLog {
    param([string]$Message)
    $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    $line = "[$ts] $Message"
    try {
        New-Item -ItemType Directory -Force -Path $guardDir | Out-Null
        Add-Content -Path $logPath -Value $line -Encoding UTF8
    } catch {
    }
}

function Test-HealthOk {
    param([string]$Url, [int]$TimeoutSec = 2)
    try {
        $resp = Invoke-RestMethod -Uri $Url -TimeoutSec $TimeoutSec
        return ($null -ne $resp -and $resp.status -eq 'ok')
    } catch {
        return $false
    }
}

function Find-GuardPython {
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\pythonw.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\pythonw.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\pythonw.exe')
    )
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) {
            return $c
        }
    }
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) {
        return $cmd.Source
    }
    $pyCandidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311\python.exe')
    )
    foreach ($c in $pyCandidates) {
        if ($c -and (Test-Path $c)) {
            return $c
        }
    }
    $pyCmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($pyCmd -and $pyCmd.Source) {
        return $pyCmd.Source
    }
    return $null
}

$guardUrl = 'http://127.0.0.1:18890/health'
$serverUrl = 'http://127.0.0.1:8890/health'

$cfgPath = Join-Path $guardDir 'config.json'
$cfgExample = Join-Path $guardDir 'config.example.json'
if (-not (Test-Path $cfgPath) -and (Test-Path $cfgExample)) {
    Copy-Item -Path $cfgExample -Destination $cfgPath -Force
    Write-LauncherLog 'Created default config.json from config.example.json'
}

if (Test-HealthOk -Url $guardUrl -TimeoutSec 2) {
    Write-LauncherLog 'Guard Proxy already running on 127.0.0.1:18890'
} else {
    $guardPy = Find-GuardPython
    $guardScript = Join-Path $guardDir 'guard_proxy.py'
    if (-not $guardPy) {
        Write-LauncherLog 'ERROR pythonw.exe/python.exe not found'
    } elseif (-not (Test-Path $guardScript)) {
        Write-LauncherLog "ERROR guard_proxy.py not found: $guardScript"
    } else {
        $env:PYTHONUTF8 = '1'
        $env:GEMINI_QUOTA_GUARD_DIR = $guardDir
        Write-LauncherLog "Starting Guard Proxy via $guardPy"
        Start-Process -FilePath $guardPy `
            -ArgumentList @("`"$guardScript`"") `
            -WorkingDirectory $guardDir `
            -WindowStyle Hidden | Out-Null

        $guardReady = $false
        for ($i = 0; $i -lt 16; $i++) {
            Start-Sleep -Milliseconds 500
            if (Test-HealthOk -Url $guardUrl -TimeoutSec 1) {
                $guardReady = $true
                break
            }
        }
        if ($guardReady) {
            Write-LauncherLog 'OK Guard Proxy is healthy on 127.0.0.1:18890'
        } else {
            Write-LauncherLog 'WARN Guard Proxy did not respond within 8s; check guard.log'
        }
    }
}

$serverDir = $env:ZOTERO_PDF2ZH_SERVER_DIR
if (-not $serverDir) {
    $serverDir = Join-Path $env:USERPROFILE 'zotero-pdf2zh\server'
}
$serverCmd = Join-Path $serverDir 'Start-Server-Windows.cmd'

if (Test-HealthOk -Url $serverUrl -TimeoutSec 2) {
    Write-LauncherLog 'Zotero PDF2zh server already running on 127.0.0.1:8890'
} elseif (-not (Test-Path $serverCmd)) {
    Write-LauncherLog "ERROR zotero-pdf2zh launcher not found: $serverCmd"
} else {
    if (-not $env:UV_DEFAULT_INDEX) {
        $env:UV_DEFAULT_INDEX = 'https://pypi.tuna.tsinghua.edu.cn/simple'
    }
    $serverLog = Join-Path $guardDir 'pdf2zh-server.log'
    $cmdLine = "/c `"`"$serverCmd`" --update-mode=off < nul >> `"$serverLog`" 2>&1`""
    Write-LauncherLog "Starting Zotero PDF2zh server from $serverDir (UV_DEFAULT_INDEX=$($env:UV_DEFAULT_INDEX))"
    Start-Process -FilePath $env:ComSpec `
        -ArgumentList $cmdLine `
        -WorkingDirectory $serverDir `
        -WindowStyle Hidden | Out-Null

    $serverReady = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-HealthOk -Url $serverUrl -TimeoutSec 1) {
            $serverReady = $true
            break
        }
    }
    if ($serverReady) {
        Write-LauncherLog 'OK Zotero PDF2zh server is healthy on 127.0.0.1:8890'
    } else {
        Write-LauncherLog 'WARN Zotero PDF2zh server did not respond within 20s; check pdf2zh-server.log'
    }
}
