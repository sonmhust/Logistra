#Requires -Version 5.1
<#
.SYNOPSIS
    Phase 7 (Giai đoạn 1) — Lệnh duy nhất tự động dựng môi trường, tải + làm sạch + ghép dữ liệu
    thành `data/phase7/dataset.parquet` kèm kiểm thử cực đoan và báo cáo `docs/reports/phase-7-data.md`.

.DESCRIPTION
    1. Ưu tiên dùng Python cục bộ tại `tools/phase7/.venv` (hoặc tạo mới từ Python trên máy nếu có).
    2. Nếu máy chưa có Python trên Windows, tự động chạy toàn bộ các bước trong một container
       `python:3.12-slim` tạm thời qua Docker (không cài gì vào container server chạy thật).
    3. Hỗ trợ tiếp tục (resume) từ đúng ngày/ô còn thiếu nếu bị ngắt giữa chừng.
#>

param(
    [string]$StartDate = "2024-01-01",
    [string]$EndDate = "2025-12-31",
    [int]$DayWorkers = 4,
    [int]$RangesPerFile = 16,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $RepoRoot

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " Phase 7 - Stage 1: Automated Data Pipeline" -ForegroundColor Cyan
Write-Host " Workspace: $RepoRoot" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# 1. Discover local Python (.venv -> system python -> AppData Python -> Docker fallback)
$VenvPy = Join-Path $RepoRoot "tools\phase7\.venv\Scripts\python.exe"
$UseDocker = $false

if (-not (Test-Path $VenvPy)) {
    $SysPy = $null
    foreach ($cand in @("python", "py")) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if ($cmd) { $SysPy = $cmd.Source; break }
    }
    if (-not $SysPy) {
        $LocalPy = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending | Select-Object -First 1
        if ($LocalPy) { $SysPy = $LocalPy.FullName }
    }

    if ($SysPy) {
        Write-Host "[env] Creating virtual environment at tools/phase7/.venv using $SysPy ..." -ForegroundColor Yellow
        & $SysPy -m venv "tools\phase7\.venv"
        if ($LASTEXITCODE -ne 0) { throw "Failed to create venv with $SysPy" }
    } else {
        Write-Host "[env] Local Python not found; checking Docker daemon for ephemeral python:3.12-slim container..." -ForegroundColor Yellow
        docker info *> $null
        if ($LASTEXITCODE -ne 0) {
            throw "Neither local Python nor running Docker daemon is available. Please start Docker Desktop or install Python 3.11+."
        }
        $UseDocker = $true
    }
}

function Invoke-Phase7Py {
    param([string[]]$PyArgs)
    if (-not $UseDocker) {
        & $VenvPy @PyArgs
        if ($LASTEXITCODE -ne 0) {
            throw "Command failed (exit $LASTEXITCODE): python $($PyArgs -join ' ')"
        }
    } else {
        $Joined = ($PyArgs | ForEach-Object { "`"$_`"" }) -join " "
        docker run --rm -v "${RepoRoot}:/work" -w /work python:3.12-slim bash -lc "pip install -q -r tools/phase7/requirements.txt && python $Joined"
        if ($LASTEXITCODE -ne 0) {
            throw "Docker Python step failed (exit $LASTEXITCODE): $Joined"
        }
    }
}

if (-not $UseDocker) {
    Write-Host "[1/6] Ensuring Python packages from tools/phase7/requirements.txt ..." -ForegroundColor Green
    & $VenvPy -m pip install -q -r "tools\phase7\requirements.txt"
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}

if (-not $SkipTests) {
    Write-Host "[2/6] Running Stage 1 extreme unit test suite (tests/test_phase7_data.py) ..." -ForegroundColor Green
    Invoke-Phase7Py @("-m", "pytest", "tests/test_phase7_data.py", "-q")
}

Write-Host "[3/6] Building 0.005 deg Census 2020 Urban Area lookup grid (Source F) ..." -ForegroundColor Green
Invoke-Phase7Py @("tools/phase7/build_urban_grid.py", "--out", "data/phase7/urban_grid.npz")

Write-Host "[4/6] Building Seattle street count-based congestion base (Sources D + E) ..." -ForegroundColor Green
Invoke-Phase7Py @("tools/phase7/build_street_labels.py", "--out", "data/phase7/street_base.parquet")

Write-Host "[5/6] Streaming & aggregating WSDOT 5-min freeway loop speeds (Source A, $StartDate .. $EndDate) ..." -ForegroundColor Green
Invoke-Phase7Py @(
    "tools/phase7/download_wsdot_loops.py",
    "--start-date", $StartDate,
    "--end-date", $EndDate,
    "--day-workers", "$DayWorkers",
    "--ranges", "$RangesPerFile",
    "--out", "data/phase7/wsdot_cabinets_hourly.parquet"
)

Write-Host "[6/6] Fetching Open-Meteo weather history (Source C) & assembling final dataset.parquet ..." -ForegroundColor Green
Invoke-Phase7Py @("tools/phase7/fetch_weather_history.py", "--out", "data/phase7/weather_history.parquet")
Invoke-Phase7Py @("tools/phase7/build_dataset.py", "--out", "data/phase7/dataset.parquet")

if (-not $SkipTests) {
    Write-Host "[verify] Running final verification against generated dataset.parquet ..." -ForegroundColor Green
    Invoke-Phase7Py @("-m", "pytest", "tests/test_phase7_data.py", "-q")
}

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " DONE! Output ready: data/phase7/dataset.parquet" -ForegroundColor Cyan
Write-Host " Report ready      : docs/reports/phase-7-data.md" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
