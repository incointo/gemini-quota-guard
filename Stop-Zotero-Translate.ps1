$ErrorActionPreference = 'Continue'

$guardDir = Join-Path $env:LOCALAPPDATA 'GeminiQuotaGuard'
$logPath = Join-Path $guardDir 'launcher.log'
$ports = @(18890, 8890)
$stopped = New-Object System.Collections.Generic.HashSet[int]

function Write-StopMsg {
    param([string]$Message)
    Write-Host $Message
    $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    try {
        if (Test-Path $guardDir) {
            Add-Content -Path $logPath -Value "[$ts] STOP $Message" -Encoding UTF8
        }
    } catch {
    }
}

foreach ($port in $ports) {
    $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    if (-not $conns) {
        Write-StopMsg "Port $port is not listening."
        continue
    }
    $pids = $conns | Select-Object -ExpandProperty OwningProcess -Unique
    foreach ($procId in $pids) {
        if (-not $procId -or $stopped.Contains([int]$procId)) {
            continue
        }
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $procId" -ErrorAction SilentlyContinue
        if ($proc) {
            $parentId = [int]$proc.ParentProcessId
            try {
                Stop-Process -Id $procId -Force -ErrorAction Stop
                [void]$stopped.Add([int]$procId)
                Write-StopMsg "Stopped PID $procId ($($proc.Name)) on port $port."
            } catch {
                Write-StopMsg "WARN failed to stop PID $procId on port ${port}: $($_.Exception.Message)"
            }
            if ($parentId -gt 0 -and -not $stopped.Contains($parentId)) {
                $parent = Get-CimInstance Win32_Process -Filter "ProcessId = $parentId" -ErrorAction SilentlyContinue
                if ($parent -and $parent.Name -ieq 'cmd.exe' -and ($parent.CommandLine -match 'Start-Server-Windows\.cmd|Start-Guard\.cmd|Start-Zotero-Translate')) {
                    try {
                        Stop-Process -Id $parentId -Force -ErrorAction SilentlyContinue
                        [void]$stopped.Add($parentId)
                        Write-StopMsg "Stopped wrapper cmd.exe PID $parentId."
                    } catch {
                    }
                }
            }
        }
    }
}

# Clean up any remaining hidden uv/cmd wrapper spawned for Start-Server-Windows.cmd
$extra = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
    ($_.Name -ieq 'cmd.exe' -and $_.CommandLine -match 'Start-Server-Windows\.cmd') -or
    ($_.Name -ieq 'uv.exe' -and $_.CommandLine -match 'server\.py')
}
foreach ($p in $extra) {
    $pidInt = [int]$p.ProcessId
    if (-not $stopped.Contains($pidInt)) {
        try {
            Stop-Process -Id $pidInt -Force -ErrorAction SilentlyContinue
            [void]$stopped.Add($pidInt)
            Write-StopMsg "Stopped helper PID $pidInt ($($p.Name))."
        } catch {
        }
    }
}
