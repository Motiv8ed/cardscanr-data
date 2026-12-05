[CmdletBinding()]
param(
    [ValidateSet("worker", "scheduler", "both", "status")]
    [string]$Component = "both",
    [switch]$Stop
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

. (Join-Path $repoRoot "scripts\live_ebay_worker_config.ps1")
$envLoader = Join-Path $repoRoot "scripts\load_supabase_env.ps1"
if (Test-Path $envLoader) {
    . $envLoader
}

$stateDir = Join-Path $repoRoot "reports\runtime"
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$workerStatePath = Join-Path $stateDir "live_ebay_worker.pid.json"
$schedulerStatePath = Join-Path $stateDir "live_ebay_scheduler.pid.json"
$profilePath = Assert-SafeLiveEbayProfilePath -ProfilePath (Join-Path $repoRoot ".browser_profiles\cardscanr")
$pythonPath = Resolve-CardScanRPythonPath -RepoRoot $repoRoot

function Get-MatchingPythonProcesses {
    param([Parameter(Mandatory = $true)][string]$CommandNeedle)
    Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
        Where-Object { $_.CommandLine -and ($_.CommandLine -like "*$CommandNeedle*") }
}

function Read-StateFile {
    param([Parameter(Mandatory = $true)][string]$Path)
    if (-not (Test-Path $Path)) { return $null }
    try {
        return Get-Content -Raw -Path $Path | ConvertFrom-Json
    } catch {
        return $null
    }
}

function Write-StateFile {
    param(
        [Parameter(Mandatory = $true)][string]$Path,
        [Parameter(Mandatory = $true)]$Payload
    )
    # Windows PowerShell 5.1 adds a BOM with Set-Content -Encoding utf8.
    $json = ($Payload | ConvertTo-Json -Depth 6) + [Environment]::NewLine
    [System.IO.File]::WriteAllText($Path, $json, (New-Object System.Text.UTF8Encoding($false)))
}

function Write-StopIntent {
    param(
        [Parameter(Mandatory = $true)][string]$Component,
        [Parameter(Mandatory = $true)][int]$ProcessId,
        [Parameter(Mandatory = $true)][string]$Reason
    )
    $path = Join-Path $stateDir ("{0}_stop_intent.json" -f $Component)
    Write-StateFile -Path $path -Payload @{
        component = $Component
        pid = $ProcessId
        reason = $Reason
        requestedAtUtc = (Get-Date).ToUniversalTime().ToString("o")
    }
}

function Stop-Component {
    param(
        [Parameter(Mandatory = $true)][string]$Needle,
        [Parameter(Mandatory = $true)][string]$StatePath,
        [Parameter(Mandatory = $true)][string]$Label,
        [string]$Reason = "ensure_runtime_stop"
    )
    $procs = @(Get-MatchingPythonProcesses -CommandNeedle $Needle)
    foreach ($proc in $procs) {
        Write-Host "[runtime] Stopping $Label PID=$($proc.ProcessId) reason=$Reason"
        $intentName = if ($Label -eq "worker") { "worker" } else { "scheduler" }
        Write-StopIntent -Component $intentName -ProcessId ([int]$proc.ProcessId) -Reason $Reason
        # Prefer a non-force stop first so wrappers can observe a cleaner exit when possible.
        try {
            Stop-Process -Id $proc.ProcessId -ErrorAction Stop
        } catch {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        }
        Start-Sleep -Milliseconds 400
        if (Get-Process -Id $proc.ProcessId -ErrorAction SilentlyContinue) {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }
    if (Test-Path $StatePath) {
        Remove-Item -Force $StatePath
    }
}

function Ensure-Worker {
    $existing = @(Get-MatchingPythonProcesses -CommandNeedle "workers/market_price_worker.py")
    if ($existing.Count -gt 0) {
        $pidValue = $existing[0].ProcessId
        $componentHealth = Get-WorkerComponentHealthJson -ProcessId $pidValue
        $healthStatus = [string]$componentHealth.status
        if ($healthStatus -eq "healthy") {
            Write-Host "[runtime] Worker already running (healthy) PID=$pidValue"
            Write-StateFile -Path $workerStatePath -Payload @{
                component = "worker"
                pid = $pidValue
                checkedAtUtc = (Get-Date).ToUniversalTime().ToString("o")
                status = "already_running_healthy"
                workerComponentHealth = $healthStatus
                gateState = $componentHealth.gateState
            }
            return
        }
        $gateState = [string]$componentHealth.gateState
        $gateReason = [string]$componentHealth.gateReason
        $note = [string]$componentHealth.note
        Write-Host "[runtime] Worker PID=$pidValue present but componentHealth=$healthStatus gate=$gateState reason=$gateReason"
        if ($note) {
            Write-Host "[runtime] $note"
        }
        Write-StateFile -Path $workerStatePath -Payload @{
            component = "worker"
            pid = $pidValue
            checkedAtUtc = (Get-Date).ToUniversalTime().ToString("o")
            status = $healthStatus
            workerComponentHealth = $healthStatus
            gateState = $gateState
            gateReason = $gateReason
            note = $note
        }
        return
    }

    # ebay.com.au rejects sold deep-links and also rejects the same Sold/Completed
    # UI filter navigation under headless Chrome (SORRY error page). Headed works.
    # Production mode is intentionally headed (EBAY_BROWSER_MODE=headed).
    Set-LiveEbayWorkerEnvironment -ProfilePath $profilePath -Headless $false
    $env:EBAY_BROWSER_HEADLESS = "false"
    $env:EBAY_BROWSER_MODE = "headed"
    Set-NativeWindowsPricingRuntimeScope
    $env:MARKET_WORKER_DEFERRED_CHALLENGE_MARKETS = "NONE"
    $env:MARKET_WORKER_CONCURRENCY = "1"
    $env:MARKET_WORKER_MAX_JOBS_PER_RUN = "1"
    $env:MARKET_WORKER_POLL_SECONDS = "5"
    # Keep single-browser safety; throughput gains come from fuller queue + less idle poll.
    $env:EBAY_BROWSER_MAX_CONCURRENCY = "1"
    # Prefer non-reuse launches; persistent reuse has TargetClosedError flakes on this host.
    $env:EBAY_BROWSER_REUSE_CONTEXT = "false"
    $env:EBAY_BROWSER_RECYCLE_AFTER_NAVIGATIONS = "20"
    # Preserve the owner-approved capped trial in canonical source.
    $env:MARKET_WORKER_ENFORCE_SAFETY_BUDGET = "true"
    $env:MARKET_WORKER_MIN_JOB_SPACING_SECONDS = "20"
    # Keep the capped single-browser trial; only healthy owned-worker waits shorten.
    $env:OWNED_DAILY_MODEST_HEALTHY_PACING = "true"
    $env:MAX_LIVE_SUBMISSIONS_PER_HOUR = "60"
    # Leave one slot inside the existing combined ceiling for reviewed AU outage recovery.
    $dailyPolicy = Get-Content -Raw -LiteralPath (Join-Path $repoRoot "config\native_au_pricing_budget.json") | ConvertFrom-Json
    if ($dailyPolicy.reservedRecoverySlots -ne 1 -or $dailyPolicy.combinedDailyLimit -ne 300) {
        throw "Invalid native AU pricing daily budget policy"
    }
    $env:MAX_LIVE_SUBMISSIONS_PER_DAY = [string]($dailyPolicy.combinedDailyLimit - $dailyPolicy.reservedRecoverySlots)
    $env:MAX_CONSECUTIVE_TRANSIENT_MARKETPLACE_FAILURES = "3"
    $env:MAX_TRANSIENT_MARKETPLACE_FAILURES_PER_HOUR = "5"

    # Owned-daily enable is controlled solely by owned_daily_full_enable.flag.
    # Ensure must never invent or persist true.
    $fullEnable = Read-OwnedDailyFullEnableFlag -StateDir $stateDir
    $env:OWNED_DAILY_FULL_ENABLE = if ($fullEnable) { "true" } else { "false" }
    if (-not $env:OWNED_DAILY_MAX_ENQUEUE) { $env:OWNED_DAILY_MAX_ENQUEUE = "25" }
    Write-LiveEbayRuntimeConfig -StateDir $stateDir -ProfilePath $profilePath -Headless $false -OwnedDailyFullEnable $fullEnable -OwnedDailyMaxEnqueue ([int]$env:OWNED_DAILY_MAX_ENQUEUE) | Out-Null
    Write-LiveEbayWorkerConfigSummary -ProfilePath $profilePath -Headless $false -PollSeconds 5 -MaxJobs 1

    # No new worker claims jobs until its selected local browser is ready.
    # Only restore a missing dedicated native browser at a preclaim boundary.
    # Existing sessions, restrictions, persistent holds and gaming remain untouched.
    $preflight = Join-Path $repoRoot "tools\ebay_runtime_preflight.py"
    $ready = $false
    if (Test-Path -LiteralPath $preflight -PathType Leaf) {
        try {
            $raw = & $pythonPath $preflight --restore-missing-native 2>$null | Out-String
            $probeExit = $LASTEXITCODE
            if ($probeExit -eq 0) {
                $receipt = $raw | ConvertFrom-Json
                $ready = ($receipt.ready -is [bool] -and $receipt.ready)
            }
        } catch {
            $ready = $false
        }
    }
    if (-not $ready) {
        Write-StateFile -Path $workerStatePath -Payload @{
            component = "worker"
            checkedAtUtc = (Get-Date).ToUniversalTime().ToString("o")
            status = "local_browser_preflight_blocked"
        }
        Write-Host "[runtime] Local browser not verified; no worker launched. Existing jobs remain queued."
        return
    }

    $stdout = Join-Path $stateDir "live_ebay_worker.out.log"
    $stderr = Join-Path $stateDir "live_ebay_worker.err.log"
    $env:PYTHONUNBUFFERED = "1"
    $argList = @(
        "-u",
        "workers/market_price_worker.py",
        "--max-jobs", "1",
        "--poll-seconds", "5"
    )
    $proc = Start-Process -FilePath $pythonPath -ArgumentList $argList `
        -WorkingDirectory $repoRoot -WindowStyle Hidden `
        -RedirectStandardOutput $stdout -RedirectStandardError $stderr `
        -PassThru
    Write-StateFile -Path $workerStatePath -Payload @{
        component = "worker"
        pid = $proc.Id
        startedAtUtc = (Get-Date).ToUniversalTime().ToString("o")
        status = "started"
        stdoutLog = $stdout
        stderrLog = $stderr
    }
    Write-Host "[runtime] Started worker PID=$($proc.Id)"
}

function Ensure-Scheduler {
    $existing = @(Get-MatchingPythonProcesses -CommandNeedle "workers/market_price_scheduler.py")
    if ($existing.Count -gt 0) {
        $pidValue = $existing[0].ProcessId
        Write-Host "[runtime] Scheduler already healthy PID=$pidValue"
        Write-StateFile -Path $schedulerStatePath -Payload @{
            component = "scheduler"
            pid = $pidValue
            checkedAtUtc = (Get-Date).ToUniversalTime().ToString("o")
            status = "already_running"
        }
        return
    }

    Set-NativeWindowsPricingRuntimeScope
    $env:MARKET_SCHEDULER_MAX_KEYS_PER_RUN = "50"
    $env:MARKET_SCHEDULER_MAX_ENQUEUES_PER_RUN = "10"
    $env:MARKET_SCHEDULER_QUEUE_LOW_WATERMARK = "4"
    $env:MARKET_SCHEDULER_QUEUE_HIGH_WATERMARK = "12"
    $env:MARKET_SCHEDULER_POLL_SECONDS = "60"
    $env:MARKET_SCHEDULER_DRY_RUN = "false"
    $env:MARKET_SCHEDULER_INCLUDE_MISSING_CACHE = "true"
    $env:MARKET_SCHEDULER_INCLUDE_STALE_CACHE = "true"
    # Once-daily owned pass runs inside this scheduler process only when flag is true.
    $fullEnable = Read-OwnedDailyFullEnableFlag -StateDir $stateDir
    $env:OWNED_DAILY_FULL_ENABLE = if ($fullEnable) { "true" } else { "false" }
    if (-not $env:OWNED_DAILY_MAX_ENQUEUE) { $env:OWNED_DAILY_MAX_ENQUEUE = "25" }
    $env:OWNED_DAILY_SYNC_KEYS = "true"
    # Scheduler shares the same persistent runtime config (headed; enable from flag).
    if (-not $env:EBAY_BROWSER_MODE) { $env:EBAY_BROWSER_MODE = "headed" }
    if (-not $env:EBAY_BROWSER_HEADLESS) { $env:EBAY_BROWSER_HEADLESS = "false" }
    Write-LiveEbayRuntimeConfig -StateDir $stateDir -ProfilePath $profilePath -Headless $false -OwnedDailyFullEnable $fullEnable -OwnedDailyMaxEnqueue ([int]$env:OWNED_DAILY_MAX_ENQUEUE) | Out-Null

    $stdout = Join-Path $stateDir "live_ebay_scheduler.out.log"
    $stderr = Join-Path $stateDir "live_ebay_scheduler.err.log"
    $env:PYTHONUNBUFFERED = "1"
    $argList = @(
        "-u",
        "workers/market_price_scheduler.py",
        "--poll-seconds", "60"
    )
    $proc = Start-Process -FilePath $pythonPath -ArgumentList $argList `
        -WorkingDirectory $repoRoot -WindowStyle Hidden `
        -RedirectStandardOutput $stdout -RedirectStandardError $stderr `
        -PassThru
    Write-StateFile -Path $schedulerStatePath -Payload @{
        component = "scheduler"
        pid = $proc.Id
        startedAtUtc = (Get-Date).ToUniversalTime().ToString("o")
        status = "started"
        stdoutLog = $stdout
        stderrLog = $stderr
        allowedMarkets = $env:MARKET_SCHEDULER_ALLOWED_MARKETS
        maxEnqueuesPerRun = 10
        queueLowWatermark = 4
        queueHighWatermark = 12
        pollSeconds = 60
    }
    Write-Host "[runtime] Started scheduler PID=$($proc.Id)"
}

function Show-Status {
    $workerProcs = @(Get-MatchingPythonProcesses -CommandNeedle "workers/market_price_worker.py")
    $schedulerProcs = @(Get-MatchingPythonProcesses -CommandNeedle "workers/market_price_scheduler.py")
    [pscustomobject]@{
        workerRunning = ($workerProcs.Count -gt 0)
        workerPids = @($workerProcs | ForEach-Object { $_.ProcessId })
        schedulerRunning = ($schedulerProcs.Count -gt 0)
        schedulerPids = @($schedulerProcs | ForEach-Object { $_.ProcessId })
        workerState = Read-StateFile -Path $workerStatePath
        schedulerState = Read-StateFile -Path $schedulerStatePath
    } | ConvertTo-Json -Depth 6
}

function Get-WorkerComponentHealthJson {
    param([Parameter(Mandatory = $true)][int]$ProcessId)
    $classifier = Join-Path $repoRoot "scripts\classify_live_ebay_component_health.py"
    if (-not (Test-Path $classifier)) {
        return @{
            status = "unknown_fail_closed"
            note = "classify_live_ebay_component_health.py missing"
            processPresent = $true
            processId = $ProcessId
        }
    }
    try {
        $raw = & $pythonPath $classifier --process-present --pid $ProcessId 2>&1 | Out-String
        return ($raw | ConvertFrom-Json)
    } catch {
        return @{
            status = "unknown_fail_closed"
            note = "Worker health classifier failed: $($_.Exception.Message)"
            processPresent = $true
            processId = $ProcessId
        }
    }
}

function Write-HealthReportBestEffort {
    try {
        $healthScript = Join-Path $repoRoot "scripts\report_ebay_pricing_health.py"
        if (Test-Path $healthScript) {
            & $pythonPath $healthScript | Out-Null
        }
    } catch {
        Write-Host "[runtime] health report skipped: $($_.Exception.Message)"
    }
}

if ($Stop) {
    if ($Component -in @("worker", "both")) {
        Stop-Component -Needle "workers/market_price_worker.py" -StatePath $workerStatePath -Label "worker" -Reason "ensure_runtime_stop"
    }
    if ($Component -in @("scheduler", "both")) {
        Stop-Component -Needle "workers/market_price_scheduler.py" -StatePath $schedulerStatePath -Label "scheduler" -Reason "ensure_runtime_stop"
    }
    Show-Status
    return
}

if ($Component -eq "status") {
    Show-Status
    return
}

if ($Component -in @("worker", "both")) {
    Ensure-Worker
}
if ($Component -in @("scheduler", "both")) {
    Ensure-Scheduler
}
if ($Component -in @("worker", "scheduler", "both", "status")) {
    Write-HealthReportBestEffort
}
Show-Status
