# Build standalone Windows package for Auto-Yaki (strictly decoupled from Nonoka Sub X & FineSub)
param(
    [switch]$Release,
    [string]$Version = "V1.3"
)
$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
Write-Host "==> 1. Building Material Design 3 Frontend..." -ForegroundColor Cyan
Push-Location (Join-Path $Root "frontend")
try {
    npm run build
    if ($LASTEXITCODE -ne 0) {
        throw "Frontend build failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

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
    Write-Host "==> Preserving existing local portable user data..." -ForegroundColor DarkCyan
    if (Test-Path $DataBackup) { Remove-Item -Recurse -Force $DataBackup }
    Move-Item -Path $UserDataDir -Destination $DataBackup
}

$IconArgs = @()
if (Test-Path $IconFile) {
    $IconArgs = @("--icon", $IconFile)
}

try {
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
        --collect-submodules "socksio" `
        --collect-all "webview" `
        --collect-all "pythonnet" `
        --collect-all "clr_loader" `
        --hidden-import "app.main" `
        --hidden-import "pystray._win32" `
        --hidden-import "tzdata" `
        --hidden-import "httpcore._sync.socks_proxy" `
        --hidden-import "httpcore._async.socks_proxy" `
        --exclude-module "nonoka_x" `
        --exclude-module "finesub" `
        --exclude-module "torch" `
        --exclude-module "numpy" `
        --distpath $OutDir `
        --workpath (Join-Path $Root "build\pyinstaller") `
        --specpath (Join-Path $Root "build\pyinstaller") `
        (Join-Path $Root "desktop\launcher.py")

    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE"
    }

    Write-Host "==> 3. Verifying zero Nonoka Sub X / FineSub code bundled..." -ForegroundColor Cyan
    $Leaked = Get-ChildItem -Path (Join-Path $OutDir "AutoYaki") -Recurse -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match "nonoka_x|finesub" }
    if ($Leaked) {
        throw "Packaging guard failed: found upstream AI engine artifacts inside dist/AutoYaki!"
    }

    if ($Release) {
        Write-Host "==> 4. Exporting clean zero-user-data Release archive..." -ForegroundColor Cyan
        $ReleaseDir = Join-Path $Root "release"
        $StageRoot = Join-Path $Root "build\release_stage"
        $StageApp = Join-Path $StageRoot "AutoYaki"
        $ZipPath = Join-Path $ReleaseDir "AutoYaki-$Version-win64.zip"

        New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null
        if (Test-Path $StageRoot) { Remove-Item -Recurse -Force $StageRoot }
        Copy-Item -Path (Join-Path $OutDir "AutoYaki") -Destination $StageApp -Recurse

        # Guarantee zero private user data, cookies, logs, or databases exist in the release zip
        $StageData = Join-Path $StageApp "data"
        if (Test-Path $StageData) { Remove-Item -Recurse -Force $StageData }
        $BadFiles = Get-ChildItem -Path $StageApp -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -match "(\.db$|\.log$|cookies|nonoka_x|finesub)" }
        if ($BadFiles) {
            throw "Release privacy guard failed: found disallowed files: $($BadFiles.FullName -join ', ')"
        }

        if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
        Compress-Archive -Path $StageApp -DestinationPath $ZipPath -CompressionLevel Optimal
        Remove-Item -Recurse -Force $StageRoot
        Write-Host "==> Clean Release archive ready: $ZipPath" -ForegroundColor Green
    }
} finally {
    if (Test-Path $DataBackup) {
        New-Item -ItemType Directory -Force -Path (Join-Path $OutDir "AutoYaki") | Out-Null
        if (-not (Test-Path $UserDataDir)) {
            Move-Item -Path $DataBackup -Destination $UserDataDir
        }
    }
}

Write-Host "==> Build complete: $OutDir\AutoYaki\AutoYaki.exe" -ForegroundColor Green
