#Requires -Version 5.1
<#
.SYNOPSIS
    Phase 7 (Giai đoạn 2) — Lệnh duy nhất: sửa khóa ô theo lưới server, train mô hình LightGBM dự đoán alpha,
    chấm điểm 1 lần trên tập test, lưu mô hình + thẻ mô hình + bảng dự phòng, viết báo cáo.

.OUTPUTS
    models/phase7/alpha_lgbm_v1.txt, models/phase7/model_card.json, models/phase7/fallback_no_weather.json
    docs/reports/phase-7-model.md (+ biểu đồ)
#>

param(
    [int]$Trials = 24,
    [double]$LatencyBudgetMs = 100,
    [double]$CountBasedWeight = 0.5,
    [switch]$SkipDataRebuild,
    [switch]$SkipLeaveCellsOut,
    [switch]$ReuseSearch
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
Set-Location $RepoRoot

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " Phase 7 - Stage 2: Train & evaluate alpha model" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

$VenvPy = Join-Path $RepoRoot "tools\phase7\.venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Host "[env] tools/phase7/.venv not found -> running Stage 1 environment bootstrap first" -ForegroundColor Yellow
    & powershell -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "run_stage1.ps1") -SkipTests
    if ($LASTEXITCODE -ne 0) { throw "Stage 1 bootstrap failed" }
}

function Invoke-Py {
    param([string[]]$PyArgs)
    & $VenvPy @PyArgs
    if ($LASTEXITCODE -ne 0) { throw "Command failed (exit $LASTEXITCODE): python $($PyArgs -join ' ')" }
}

Write-Host "[1/6] Installing Python packages (incl. lightgbm) ..." -ForegroundColor Green
& $VenvPy -m pip install -q -r "tools\phase7\requirements.txt"
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

if (-not $SkipDataRebuild) {
    Write-Host "[2/6] Step 2.0: re-key dataset to the server WeatherGrid (36x79 = 2,844 cells) ..." -ForegroundColor Green
    Invoke-Py @("tools/phase7/build_urban_grid.py")
    Invoke-Py @("tools/phase7/build_street_labels.py")
    Invoke-Py @("tools/phase7/download_wsdot_loops.py")
    Invoke-Py @("tools/phase7/fetch_weather_history.py")
    Invoke-Py @("tools/phase7/build_dataset.py")
}

Write-Host "[3/6] Stage 1 data tests (incl. server grid match) ..." -ForegroundColor Green
Invoke-Py @("-m", "pytest", "tests/test_phase7_data.py", "-q")

Write-Host "[4/6] Hyper-parameter search ($Trials trials) + final fit on train+valid ..." -ForegroundColor Green
Invoke-Py (@("tools/phase7/train_model.py", "--trials", "$Trials", "--latency-budget-ms", "$LatencyBudgetMs",
            "--count-based-weight", "$CountBasedWeight") + $(if ($ReuseSearch) { @("--reuse-search") } else { @() }))

Write-Host "[5/6] Evaluate once on test + leave-cells-out + corridor ETA + report ..." -ForegroundColor Green
$EvalArgs = @("tools/phase7/evaluate_model.py")
if ($SkipLeaveCellsOut) { $EvalArgs += "--skip-lco" }
Invoke-Py $EvalArgs

Write-Host "[6/6] Stage 2 model tests ..." -ForegroundColor Green
Invoke-Py @("-m", "pytest", "tests/test_phase7_model.py", "-q")

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host " DONE! Model : models/phase7/alpha_lgbm_v1.txt" -ForegroundColor Cyan
Write-Host "       Report: docs/reports/phase-7-model.md" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan
