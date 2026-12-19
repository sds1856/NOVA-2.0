<#
.SYNOPSIS
  NOVA 2.0 M8 - local AI benchmark (plan section 8). Facts for the owner's choice of
  default model; nothing is chosen automatically.

.DESCRIPTION
  Steps:
    1  conditions     CPU, cores, RAM, Windows edition and build, power plan, mains
                      power, 60 s of background CPU and the five busiest programs (names
                      only). Refuses to continue if the PC is busier than -IdleCpuLimit.
    2  downloads      the llama.cpp server and each model, one at a time, each shown
                      with its licence, size, host and SHA-256 and approved by you
                      typing yes (-SkipDownloads if they are already installed).
    3  cold runs      3 per model, NOVA restarted each time (first load in a new process)
    4  warm runs      5 repetitions of each prompt, threads 4, ctx 4096; again with ctx
                      8192 (for the long prompt); one comparison with threads 8
    5  report         bench-m8-report.md and the JSON records, in the results folder

  If any download or run fails, the script stops at once with exit code 1, writes
  INCOMPLETE.txt into the results folder, and makes no report; NOVA also refuses to
  build a report from a folder that holds INCOMPLETE.txt. Every run appends its records
  to bench-<model>.json in a new results-<date-time> folder, so repeated cold and warm
  runs are all kept and an earlier session is never overwritten.

  Safety:
  - Everything is under -Root (default C:\nova-verify\bench-m8). NOVA_HOME points there
    for every NOVA this script starts; %LOCALAPPDATA%\NOVA is never opened. NOVA itself
    refuses to benchmark in a folder not named bench-m8.
  - No API key, no paid service. Network use is only the downloads you approve in step 2
    (from the hosts listed in NOVA's reviewed catalogue). The benchmark itself talks
    only to NOVA's own llama-server on 127.0.0.1.
  - Read-only system queries: CIM classes, Get-Process and "powercfg /getactivescheme".
    The computer name and user name are not recorded.
  - No administrator rights. Windows PowerShell 5.1 (also runs on PowerShell 7).

  Before you start: close other programs, plug in the charger, and if you can, choose
  the "High performance" power plan (or note the plan used; the script records it).
  Downloads are about 4 GB. Runs take about 30-60 minutes.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\bench-m8.ps1 -ServerId <id> -Models <id1>,<id2>
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$ServerId,
    [Parameter(Mandatory = $true)][string[]]$Models,
    [string]$Root = "C:\nova-verify\bench-m8",
    [int]$IdleCpuLimit = 10,
    [switch]$Rebooted,
    [switch]$SkipDownloads
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version 2.0

$repo = Split-Path -Parent $PSScriptRoot
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$results = Join-Path $Root "results-$stamp"
New-Item -ItemType Directory -Force -Path $results | Out-Null
$env:NOVA_HOME = $Root
$prompts = Join-Path $repo "tests\fixtures\bench"

function Invoke-Nova([string[]]$Arguments) {
    Push-Location $repo
    try {
        & uv run --frozen nova @Arguments
        return $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

function Get-TotalCpu {
    $p = Get-CimInstance -ClassName Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'"
    return [double]$p.PercentProcessorTime
}

# ---------------------------------------------------------------- 1 conditions
Write-Host "Step 1: recording conditions (60 s of background CPU)..."
$cpu = Get-CimInstance -ClassName Win32_Processor | Select-Object -First 1
$os = Get-CimInstance -ClassName Win32_OperatingSystem
$cs = Get-CimInstance -ClassName Win32_ComputerSystem
$plan = (& powercfg /getactivescheme) -join " "
$battery = Get-CimInstance -ClassName Win32_Battery -ErrorAction SilentlyContinue
if ($null -eq $battery) { $power = "no battery (desktop)" }
elseif ($battery.BatteryStatus -eq 2) { $power = "on mains" }
else { $power = "ON BATTERY (status $($battery.BatteryStatus))" }

$before = @{}
foreach ($proc in Get-Process) { $before[$proc.Id] = $proc.CPU }
$samples = @()
for ($i = 0; $i -lt 60; $i++) {
    $samples += Get-TotalCpu
    Start-Sleep -Seconds 1
}
$busiest = Get-Process | ForEach-Object {
    $start = $before[$_.Id]
    if ($null -ne $start -and $null -ne $_.CPU) {
        [pscustomobject]@{ Name = $_.ProcessName; Used = $_.CPU - $start }
    }
} | Sort-Object Used -Descending | Select-Object -First 5
$idle = [math]::Round(($samples | Measure-Object -Average).Average, 1)

$conditions = [ordered]@{
    "CPU" = $cpu.Name.Trim()
    "Cores / threads" = "$($cpu.NumberOfCores) / $($cpu.NumberOfLogicalProcessors)"
    "RAM" = "$([math]::Round($cs.TotalPhysicalMemory / 1GB, 1)) GB"
    "Windows" = "$($os.Caption) (build $($os.BuildNumber))"
    "Power plan" = $plan
    "Power source" = $power
    "Background CPU before start (60 s average, %)" = $idle
    "Five busiest programs before start" = @($busiest | ForEach-Object { $_.Name })
    "Rebooted before the first cold run" = [bool]$Rebooted
    "Generation" = "temperature 0, seed 42, max_tokens 256, no prompt cache"
    "Idle between runs" = "10 s"
}
$conditions | ConvertTo-Json -Depth 3 | Set-Content -Encoding UTF8 (Join-Path $results "conditions.json")
if ($idle -gt $IdleCpuLimit) {
    Write-Host "The PC is busy (background CPU $idle % > $IdleCpuLimit %). Close programs and try again."
    exit 1
}

# ---------------------------------------------------------------- 2 downloads
if (-not $SkipDownloads) {
    foreach ($id in @($ServerId) + $Models) {
        Write-Host "Step 2: download $id (read the licence, size, host and hash, then type yes)"
        $code = Invoke-Nova @("--download-model", $id)
        if ($code -ne 0) { Write-Host "Download of $id did not complete; stopping."; exit 1 }
    }
}

# ---------------------------------------------------------------- 3 and 4 runs
function Invoke-Run([string]$Model, [string]$Phase, [int]$Threads, [int]$Ctx, [int]$Reps) {
    $out = Join-Path $results "bench-$Model.json"
    $code = Invoke-Nova @(
        "--benchmark-local", $Model, "--bench-phase", $Phase,
        "--bench-threads", "$Threads", "--bench-ctx", "$Ctx", "--bench-reps", "$Reps",
        "--bench-prompts", $prompts, "--bench-out", $out
    )
    if ($code -ne 0) {
        $what = "$Model $Phase threads $Threads ctx $Ctx"
        "Stopped: the run '$what' failed (exit code $code). No report was made." |
            Set-Content -Encoding UTF8 (Join-Path $results "INCOMPLETE.txt")
        Write-Host "Run failed: $what. Stopping; no report is made from incomplete results."
        exit 1
    }
    Start-Sleep -Seconds 10
}

foreach ($model in $Models) {
    Write-Host "Step 3: cold runs for $model"
    for ($i = 1; $i -le 3; $i++) { Invoke-Run $model "cold" 4 4096 1 }
    Write-Host "Step 4: warm runs for $model"
    Invoke-Run $model "warm" 4 4096 5
    Invoke-Run $model "warm" 4 8192 5
    Invoke-Run $model "warm" 8 4096 5
}

# ---------------------------------------------------------------- 5 report
Write-Host "Step 5: report"
$code = Invoke-Nova @("--benchmark-report", $results)
Write-Host "Results: $results"
exit $code
