param(
    [string]$BaseDir = "E:\a_shujuhuice",
    [string]$Proxy = ""
)

$ErrorActionPreference = "Stop"

function Write-Step {
    param([string]$Message)
    Write-Host "[auto-setup] $Message"
}

function Invoke-Python {
    param(
        [Parameter(Mandatory = $true)][string]$Exe,
        [string[]]$PrefixArgs = @(),
        [Parameter(Mandatory = $true)][string[]]$Args
    )
    & $Exe @PrefixArgs @Args
    if ($LASTEXITCODE -ne 0) {
        throw "Python command failed: $Exe $($PrefixArgs + $Args -join ' ')"
    }
}

function Resolve-PythonCandidate {
    $candidates = @(
        @{ Name = "python"; Exe = "python"; PrefixArgs = @() },
        @{ Name = "py-3.13"; Exe = "py"; PrefixArgs = @("-3.13") },
        @{ Name = "py-3.12"; Exe = "py"; PrefixArgs = @("-3.12") },
        @{ Name = "py-3.11"; Exe = "py"; PrefixArgs = @("-3.11") },
        @{ Name = "python3"; Exe = "python3"; PrefixArgs = @() }
    )

    foreach ($one in $candidates) {
        try {
            $version = & $one.Exe @($one.PrefixArgs + @("-c", "import sys;print(f'{sys.version_info.major}.{sys.version_info.minor}')")) 2>$null
            if ($LASTEXITCODE -ne 0) {
                continue
            }
            $ver = [string]$version
            if ($ver -match "^3\.(1[0-3])$") {
                Write-Step "using python candidate: $($one.Name) (version $ver)"
                return $one
            }
        } catch {
            continue
        }
    }

    throw "No usable Python 3.10~3.13 found. Python 3.14 is not recommended for this project."
}

$project = (Resolve-Path $BaseDir).Path
Set-Location $project

$requirements = Join-Path $project "scripts\requirements_win.txt"
$wheelhouse = Join-Path $project ".deps\wheelhouse"
$vendorCache = Join-Path $project ".vendor_cache"
$venvDir = Join-Path $project ".venv"
$venvPython = Join-Path $venvDir "Scripts\python.exe"
$vendorSetup = Join-Path $project "scripts\00_vendor_setup.py"

if (!(Test-Path $requirements)) {
    throw "Missing requirements file: $requirements"
}

New-Item -ItemType Directory -Force -Path $wheelhouse | Out-Null

if (Test-Path $vendorCache) {
    Write-Step "sync wheels from .vendor_cache -> .deps\\wheelhouse"
    Get-ChildItem -Path $vendorCache -Filter *.whl -File -ErrorAction SilentlyContinue | ForEach-Object {
        $dst = Join-Path $wheelhouse $_.Name
        if (!(Test-Path $dst)) {
            Copy-Item -Path $_.FullName -Destination $dst -Force
        }
    }
}

if (![string]::IsNullOrWhiteSpace($Proxy)) {
    $env:HTTP_PROXY = $Proxy
    $env:HTTPS_PROXY = $Proxy
    Write-Step "proxy set: $Proxy"
}

$py = Resolve-PythonCandidate
$venvReady = $false

try {
    if (!(Test-Path $venvPython)) {
        Write-Step "creating venv at $venvDir"
        Invoke-Python -Exe $py.Exe -PrefixArgs $py.PrefixArgs -Args @("-m", "venv", $venvDir)
    }
    if (Test-Path $venvPython) {
        Write-Step "ensure pip in venv"
        & $venvPython -m pip --version 1>$null 2>$null
        if ($LASTEXITCODE -ne 0) {
            & $venvPython -m ensurepip --upgrade
            if ($LASTEXITCODE -ne 0) {
                throw "ensurepip failed"
            }
        }

        Write-Step "ensure setuptools/wheel in venv"
        & $venvPython -m pip show setuptools wheel 1>$null 2>$null
        if ($LASTEXITCODE -ne 0) {
            & $venvPython -m pip install --no-index --find-links "$wheelhouse" setuptools wheel
            if ($LASTEXITCODE -ne 0) {
                Write-Step "warning: setuptools/wheel install failed; continuing with current environment"
            }
        }

        $wheelCount = (Get-ChildItem -Path $wheelhouse -Filter *.whl -File -ErrorAction SilentlyContinue | Measure-Object).Count
        if ($wheelCount -gt 0) {
            Write-Step "offline install from wheelhouse ($wheelCount wheels)"
            & $venvPython -m pip install --no-index --find-links "$wheelhouse" -r "$requirements"
            if ($LASTEXITCODE -ne 0) {
                Write-Step "offline install failed; fallback to online install"
                & $venvPython -m pip install -r "$requirements"
                if ($LASTEXITCODE -ne 0) {
                    throw "pip install failed"
                }
            }
        } else {
            Write-Step "wheelhouse empty; using online install"
            & $venvPython -m pip install -r "$requirements"
            if ($LASTEXITCODE -ne 0) {
                throw "pip install failed"
            }
        }

        Write-Step "skip wheel cache refresh (stability mode)"

        $venvReady = $true
    }
} catch {
    Write-Step "venv setup failed; fallback to vendor-only mode"
    Write-Step $_.Exception.Message
}

$needVendorBootstrap = $true
if ($venvReady) {
    & $venvPython -c "import akshare, pandas_ta, fastparquet, yaml, customtkinter" 1>$null 2>$null
    if ($LASTEXITCODE -eq 0) {
        Write-Step "venv imports already ok; skip vendor bootstrap"
        $needVendorBootstrap = $false
    }
}

if ($needVendorBootstrap -and (Test-Path $vendorSetup)) {
    Write-Step "run vendor bootstrap (project-local .vendor)"
    if ($venvReady) {
        if (![string]::IsNullOrWhiteSpace($Proxy)) {
            & $venvPython $vendorSetup --base-dir $project --proxy $Proxy
        } else {
            & $venvPython $vendorSetup --base-dir $project
        }
        if ($LASTEXITCODE -ne 0) {
            throw "vendor bootstrap failed in venv mode"
        }
    } else {
        $vendorArgs = @($vendorSetup, "--base-dir", $project)
        if (![string]::IsNullOrWhiteSpace($Proxy)) {
            $vendorArgs += @("--proxy", $Proxy)
        }
        Invoke-Python -Exe $py.Exe -PrefixArgs $py.PrefixArgs -Args $vendorArgs
    }
}

if ($venvReady -and (-not $needVendorBootstrap)) {
    Write-Step "verifying imports in venv mode"
    $verifyCode = "import akshare, pandas_ta, fastparquet, yaml, customtkinter; print('import_check=ok')"
    & $venvPython -c $verifyCode
    if ($LASTEXITCODE -ne 0) {
        throw "import check failed"
    }
} else {
    Write-Step "verifying imports with project-local .vendor"
    $verifyCode = "import sys; sys.path.insert(0, r'$project\\.vendor'); import akshare, pandas_ta, fastparquet, yaml, customtkinter; print('import_check=ok')"
    if ($venvReady) {
        & $venvPython -c $verifyCode
        if ($LASTEXITCODE -ne 0) {
            throw "import check failed"
        }
    } else {
        Invoke-Python -Exe $py.Exe -PrefixArgs $py.PrefixArgs -Args @("-c", $verifyCode)
    }
}

$runnerCmd = Join-Path $project "scripts\use_venv.cmd"
if ($venvReady -and (-not $needVendorBootstrap)) {
@"
@echo off
setlocal
set PROJECT_DIR=%~dp0..
if exist "%PROJECT_DIR%\.venv\Scripts\python.exe" (
  "%PROJECT_DIR%\.venv\Scripts\python.exe" %*
) else (
  python %*
)
"@ | Set-Content -Path $runnerCmd -Encoding ASCII
} else {
@"
@echo off
setlocal
set PROJECT_DIR=%~dp0..
set PYTHONPATH=%PROJECT_DIR%\.vendor;%PYTHONPATH%
if exist "%PROJECT_DIR%\.venv\Scripts\python.exe" (
  "%PROJECT_DIR%\.venv\Scripts\python.exe" %*
) else (
  python %*
)
"@ | Set-Content -Path $runnerCmd -Encoding ASCII
}

Write-Step "done"
if ($venvReady) {
    Write-Step "venv python: $venvPython"
} else {
    Write-Step "venv unavailable; using system python + .vendor mode"
}
Write-Step "wheelhouse: $wheelhouse"
