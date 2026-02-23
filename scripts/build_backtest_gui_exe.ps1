param(
    [string]$BaseDir = "E:\a_shujuhuice",
    [switch]$ForceInstallPyInstaller
)

$ErrorActionPreference = "Stop"
Set-Location $BaseDir

$python = "python"
$entry = Join-Path $BaseDir "scripts\07_backtest_gui.py"
$distDir = Join-Path $BaseDir "dist"
$tmpRoot = Join-Path $BaseDir ".tmp\pyinstaller_backtest_gui"
$buildDir = Join-Path $tmpRoot "build"
$specDir = $tmpRoot
$vendorPath = Join-Path $BaseDir ".vendor"
$pyiVendorPath = Join-Path $BaseDir ".pyi_vendor"
$mplConfigDir = Join-Path $BaseDir ".mplconfig"

if (!(Test-Path $entry)) {
    throw "entry script not found: $entry"
}

New-Item -ItemType Directory -Force -Path $mplConfigDir | Out-Null
$env:MPLCONFIGDIR = $mplConfigDir
$env:SKIP_VENDOR_BOOTSTRAP = "1"

if (Test-Path $pyiVendorPath) {
    # Keep isolated build runtime self-contained by syncing required packages
    # from .vendor into .pyi_vendor. This avoids depending on site-packages.
    if (Test-Path $vendorPath) {
        $syncPatterns = @(
            "yaml",
            "pyyaml-*.dist-info",
            "customtkinter",
            "customtkinter-*.dist-info",
            "darkdetect",
            "darkdetect-*.dist-info",
            "akshare",
            "akshare-*.dist-info",
            "pandas_ta",
            "pandas_ta-*.dist-info"
        )
        foreach ($pattern in $syncPatterns) {
            $matches = Get-ChildItem -Path $vendorPath -Filter $pattern -ErrorAction SilentlyContinue
            foreach ($one in $matches) {
                $dst = Join-Path $pyiVendorPath $one.Name
                if (Test-Path $dst) {
                    Remove-Item -Recurse -Force $dst -ErrorAction SilentlyContinue
                }
                Copy-Item -Recurse -Force $one.FullName $dst
            }
        }
    }

    if ([string]::IsNullOrWhiteSpace($env:PYTHONPATH)) {
        $env:PYTHONPATH = $pyiVendorPath
    } else {
        $env:PYTHONPATH = "$pyiVendorPath;$($env:PYTHONPATH)"
    }
    Write-Host "Use isolated PyInstaller runtime: $pyiVendorPath"
}

if ((Test-Path $vendorPath) -and ($env:BUILD_USE_VENDOR -eq "1")) {
    if ([string]::IsNullOrWhiteSpace($env:PYTHONPATH)) {
        $env:PYTHONPATH = $vendorPath
    } else {
        $env:PYTHONPATH = "$vendorPath;$($env:PYTHONPATH)"
    }
    Write-Host "BUILD_USE_VENDOR=1, include .vendor in PYTHONPATH"
} elseif (Test-Path $vendorPath) {
    Write-Host ".vendor detected but skipped for build (set BUILD_USE_VENDOR=1 to enable)."
}

if ($ForceInstallPyInstaller) {
    & $python -m pip install -U pyinstaller
}

& $python -m PyInstaller --version | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "PyInstaller not found, installing..."
    & $python -m pip install -U pyinstaller
    if ($LASTEXITCODE -ne 0) {
        throw "failed to install pyinstaller"
    }
    & $python -m PyInstaller --version | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "pyinstaller still unavailable after install"
    }
}

New-Item -ItemType Directory -Force -Path $distDir | Out-Null
New-Item -ItemType Directory -Force -Path $buildDir | Out-Null
New-Item -ItemType Directory -Force -Path $specDir | Out-Null

& $python -m PyInstaller `
    --noconfirm `
    --clean `
    --onedir `
    --windowed `
    --hidden-import akshare `
    --hidden-import pandas `
    --hidden-import numpy `
    --hidden-import pandas_ta `
    --hidden-import matplotlib `
    --hidden-import yaml `
    --name "QuantBacktestGUI" `
    --distpath $distDir `
    --workpath $buildDir `
    --specpath $specDir `
    --paths $BaseDir `
    $entry
if ($LASTEXITCODE -ne 0) {
    throw "pyinstaller build failed"
}

$exePath = Join-Path $distDir "QuantBacktestGUI\QuantBacktestGUI.exe"
Write-Host ""
Write-Host "Build finished."
Write-Host "EXE path: $exePath"
Write-Host "Run it and set BaseDir to your project root if needed."
