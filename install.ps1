param(
    [switch]$CreateShortcut
)

$ErrorActionPreference = 'Stop'
$srcDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$destDir = Join-Path $env:LOCALAPPDATA 'GeminiQuotaGuard'

New-Item -ItemType Directory -Force -Path $destDir | Out-Null

foreach ($file in @('guard_proxy.py', 'Start-Guard.cmd', 'Start-Zotero-Translate.cmd', 'config.example.json')) {
    Copy-Item -Path (Join-Path $srcDir $file) -Destination (Join-Path $destDir $file) -Force
}

$cfgDest = Join-Path $destDir 'config.json'
if (-not (Test-Path $cfgDest)) {
    Copy-Item -Path (Join-Path $srcDir 'config.example.json') -Destination $cfgDest
    Write-Host "已生成默认配置：$cfgDest"
} else {
    Write-Host "保留已有配置：$cfgDest"
}

if ($CreateShortcut) {
    $ws = New-Object -ComObject WScript.Shell
    $desktop = [Environment]::GetFolderPath('Desktop')
    $lnkPath = Join-Path $desktop '启动 Zotero 翻译服务.lnk'
    $sc = $ws.CreateShortcut($lnkPath)
    $sc.TargetPath = Join-Path $destDir 'Start-Zotero-Translate.cmd'
    $sc.WorkingDirectory = $destDir
    $sc.Description = '启动 Gemini 赠金守卫代理与 Zotero PDF2zh 翻译服务'
    $sc.IconLocation = "$env:SystemRoot\System32\shell32.dll,14"
    $sc.Save()
    Write-Host "已创建桌面快捷方式：$lnkPath"
}

Write-Host "安装完成。启动目录：$destDir"
Write-Host "双击 Start-Guard.cmd 启动代理，或双击 Start-Zotero-Translate.cmd 同时启动代理与 Zotero PDF2zh Server。"
