param(
    [string]$Version = "1.0.0"
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot
try {
    Write-Host "==> Running unit tests..."
    python -m unittest test_file_searcher.py
    if ($LASTEXITCODE -ne 0) {
        throw "Unit tests failed."
    }

    Write-Host "==> Building standalone app with PyInstaller (--onedir)..."
    python -m PyInstaller `
        --noconfirm `
        --clean `
        --windowed `
        --onedir `
        --name "YanisSearcher" `
        --icon "app_icon.ico" `
        --add-data "app_icon.ico;." `
        gui_searcher.py
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed."
    }

    $PortableZip = Join-Path $ProjectRoot "dist\YanisSearcher_Portable_v$Version.zip"
    if (Test-Path $PortableZip) {
        Remove-Item -Force $PortableZip
    }
    Write-Host "==> Creating portable zip: $PortableZip"
    Compress-Archive -Path (Join-Path $ProjectRoot "dist\YanisSearcher\*") -DestinationPath $PortableZip

    $IsccCandidates = @(
        (Get-Command "iscc" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    ) | Where-Object { $_ -and (Test-Path $_) }

    $Iscc = $IsccCandidates | Select-Object -First 1
    if (-not $Iscc) {
        Write-Warning "Inno Setup (ISCC.exe) not found. Portable zip was created, skipping Setup.exe."
        exit 0
    }

    Write-Host "==> Building Windows installer with Inno Setup ($Iscc)..."
    & $Iscc "/DMyAppVersion=$Version" (Join-Path $ProjectRoot "installer\setup.iss")
    if ($LASTEXITCODE -ne 0) {
        throw "Inno Setup build failed."
    }

    Write-Host "==> Build completed! Artifacts in dist\ and dist\installer\"
}
finally {
    Pop-Location
}
