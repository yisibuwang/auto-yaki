# Build standalone Windows package for Auto-Yaki (strictly decoupled from Nonoka Sub X)
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
Write-Host "==> 1. Building Material Design 3 Frontend..." -ForegroundColor Cyan
Push-Location (Join-Path $Root "frontend")
npm run build
Pop-Location

$DistFrontend = Join-Path $Root "frontend\dist"
if (-not (Test-Path (Join-Path $DistFrontend "index.html"))) {
    throw "frontend/dist/index.html missing after build"
}

Write-Host "==> 2. Packaging standalone Windows app via PyInstaller (excluding vendor/)..." -ForegroundColor Cyan
$Python = Join-Path $Root "backend\.venv\Scripts\python.exe"
$OutDir = Join-Path $Root "dist"
$AssetsDir = Join-Path $Root "desktop\assets"
$IconFile = Join-Path $AssetsDir "app_icon.ico"
$UserDataDir = Join-Path $OutDir "AutoYaki\data"
$DataBackup = Join-Path $Root "build\data_backup_tmp"

if (Test-Path $UserDataDir) {
    Write-Host "==> Preserving existing portable user data..." -ForegroundColor DarkCyan
    if (Test-Path $DataBackup) { Remove-Item -Recurse -Force $DataBackup }
    Move-Item -Path $UserDataDir -Destination $DataBackup
}

$IconArgs = @()
if (Test-Path $IconFile) {
    $IconArgs = @("--icon", $IconFile)
}

& $Python -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --windowed `
    --name "AutoYaki" `
    @IconArgs `
    --paths (Join-Path $Root "backend") `
    --add-data "$DistFrontend;frontend_dist" `
    --add-data "$AssetsDir;assets" `
    --collect-submodules "uvicorn" `
    --collect-submodules "apscheduler" `
    --collect-submodules "pystray" `
    --collect-all "webview" `
    --collect-all "pythonnet" `
    --collect-all "clr_loader" `
    --hidden-import "app.main" `
    --hidden-import "pystray._win32" `
    --hidden-import "tzdata" `
    --exclude-module "nonoka_x" `
    --exclude-module "finesub" `
    --exclude-module "torch" `
    --exclude-module "numpy" `
    --distpath $OutDir `
    --workpath (Join-Path $Root "build\pyinstaller") `
    --specpath (Join-Path $Root "build\pyinstaller") `
    (Join-Path $Root "desktop\launcher.py")

if ($LASTEXITCODE -ne 0) {
    if (Test-Path $DataBackup) {
        New-Item -ItemType Directory -Force -Path (Join-Path $OutDir "AutoYaki") | Out-Null
        Move-Item -Path $DataBackup -Destination $UserDataDir
    }
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

if (Test-Path $DataBackup) {
    Move-Item -Path $DataBackup -Destination $UserDataDir
}

Write-Host "==> 3. Verifying zero Nonoka Sub X code bundled..." -ForegroundColor Cyan
$Leaked = Get-ChildItem -Path (Join-Path $OutDir "AutoYaki") -Recurse -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match "nonoka_x|finesub" }
if ($Leaked) {
    throw "Packaging guard failed: found Nonoka Sub X artifacts inside dist/AutoYaki!"
}

Write-Host "==> Build complete: $OutDir\AutoYaki\AutoYaki.exe" -ForegroundColor Green
