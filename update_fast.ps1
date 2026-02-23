param(
    [string]$Proxy = "http://127.0.0.1:10808",
    [string]$PythonExe = "python",
    [int]$DailyWorkers = 8,
    [int]$Min30Workers = 8,
    [switch]$DailyOnly,
    [switch]$Min30Only,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

function Get-StatusCount {
    param(
        [Parameter(Mandatory = $true)][array]$Rows,
        [Parameter(Mandatory = $true)][string]$Status
    )
    return ($Rows | Where-Object { $_.status -eq $Status }).Count
}

function Invoke-FetchStep {
    param(
        [Parameter(Mandatory = $true)][string]$StepName,
        [Parameter(Mandatory = $true)][string[]]$Args,
        [Parameter(Mandatory = $true)][string]$SummaryPath,
        [switch]$DryRunStep
    )

    Write-Host ""
    Write-Host "=== $StepName ==="
    Write-Host "Command: $PythonExe $($Args -join ' ')"

    if ($DryRunStep) {
        Write-Host "[DryRun] skipped execution"
        return
    }

    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    & $PythonExe @Args
    $exitCode = $LASTEXITCODE
    $sw.Stop()

    if ($exitCode -ne 0) {
        throw "$StepName failed, exit code: $exitCode"
    }

    if (Test-Path $SummaryPath) {
        $rows = Import-Csv $SummaryPath
        $total = $rows.Count
        $ok = Get-StatusCount -Rows $rows -Status "ok"
        $skip = Get-StatusCount -Rows $rows -Status "skip"
        $error = Get-StatusCount -Rows $rows -Status "error"
        Write-Host "Result: total=$total ok=$ok skip=$skip error=$error elapsed=$([math]::Round($sw.Elapsed.TotalSeconds,2))s"
    } else {
        Write-Host "Result: summary not found -> $SummaryPath"
        Write-Host "Elapsed: $([math]::Round($sw.Elapsed.TotalSeconds,2))s"
    }
}

if ($DailyOnly -and $Min30Only) {
    throw "Use only one of -DailyOnly or -Min30Only."
}

$scriptRoot = (Resolve-Path $PSScriptRoot).Path
$expectedRoot = (Resolve-Path "E:\a_shujuhuice").Path

if ($scriptRoot -ne $expectedRoot) {
    throw "This script must be placed and run in E:\a_shujuhuice. Current: $scriptRoot"
}

Set-Location $scriptRoot

if (-not (Test-Path ".\scripts\01_data_fetcher.py")) {
    throw "Missing scripts\01_data_fetcher.py under $scriptRoot"
}

$env:HTTP_PROXY = $Proxy
$env:HTTPS_PROXY = $Proxy

$globalSw = [System.Diagnostics.Stopwatch]::StartNew()
Write-Host "Project root: $scriptRoot"
Write-Host "Proxy: $Proxy"
Write-Host "Python: $PythonExe"

if (-not $Min30Only) {
    Invoke-FetchStep `
        -StepName "Daily Incremental Update" `
        -Args @("scripts\01_data_fetcher.py", "--freq", "daily", "--proxy", $Proxy, "--workers", "$DailyWorkers") `
        -SummaryPath ".\results\fetch_daily_summary.csv" `
        -DryRunStep:$DryRun
}

if (-not $DailyOnly) {
    Invoke-FetchStep `
        -StepName "30m Incremental Update" `
        -Args @("scripts\01_data_fetcher.py", "--freq", "30m", "--proxy", $Proxy, "--workers", "$Min30Workers") `
        -SummaryPath ".\results\fetch_summary.csv" `
        -DryRunStep:$DryRun
}

$globalSw.Stop()
Write-Host ""
Write-Host "Done. Total elapsed: $([math]::Round($globalSw.Elapsed.TotalMinutes,2)) min"
