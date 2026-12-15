param(
    [switch]$OneDirOnly,
    [switch]$OneFileOnly
)

$ErrorActionPreference = "Stop"
$appDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $appDir

$py = "$appDir\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }

$appName = "BOSS直聘抓取桌面端"

$commonArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--noconsole",
    "--name", $appName,
    "--add-data", "web;web",
    "--add-data", "vendor\data;vendor\data",
    "--collect-all", "webview",
    "--collect-all", "clr_loader",
    "--collect-all", "pythonnet",
    "--hidden-import", "vendor.boss_cdp_raw",
    "--hidden-import", "vendor.job_summary",
    "--hidden-import", "requests",
    "--hidden-import", "websocket",
    "--hidden-import", "bottle",
    "--hidden-import", "proxy_tools",
    "--hidden-import", "cffi",
    "--hidden-import", "_cffi_backend",
    "--exclude-module", "PySide6",
    "--exclude-module", "shiboken6",
    "--exclude-module", "PyQt5",
    "--exclude-module", "PyQt6",
    "--exclude-module", "qtpy",
    "--exclude-module", "tkinter",
    "--exclude-module", "unittest",
    "--exclude-module", "pytest"
)

if (-not $OneFileOnly) {
    Write-Output "=== Building portable directory (--onedir) ==="
    & $py @commonArgs --onedir --distpath "$appDir\dist_portable" --workpath "$appDir\build\onedir" "$appDir\app.py"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    New-Item -ItemType Directory -Force -Path "$appDir\dist" | Out-Null
    $zipPath = "$appDir\dist\${appName}_绿色便携版.zip"
    if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
    Compress-Archive -Path "$appDir\dist_portable\$appName\*" -DestinationPath $zipPath -CompressionLevel Optimal
    Write-Output "Portable ZIP ready: $zipPath"
}

if (-not $OneDirOnly) {
    Write-Output "=== Building single-file EXE (--onefile) ==="
    & $py @commonArgs --onefile --distpath "$appDir\dist" --workpath "$appDir\build\onefile" "$appDir\app.py"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Write-Output "Single-file EXE ready: $appDir\dist\$appName.exe"
}
