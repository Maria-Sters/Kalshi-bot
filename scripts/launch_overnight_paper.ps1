#Requires -Version 5.1
<#
.SYNOPSIS
    Launch a detached, multi-hour PAPER-trading session for the B-prefix
    alpha strategy so it can run overnight and bank 30+ settled trades.

.DESCRIPTION
    Starts scripts/paper_trade_b_prefix.py as a hidden, detached process
    that survives this terminal closing. PAPER ONLY -- the runner never
    places real orders. Redirects stdout/stderr to timestamped logs under
    data/paper_trades/ and writes a .meta.json with the PID + paths so a
    later session can find and stop it.

    Credentials come from .env (PHANTOM_ENV=prod + prod key path) which
    phantom.config.load() reads at runtime -- this launcher sets no secrets.

    Settlement defaults to --settle-source brti: the runner self-streams the
    live CF Benchmarks BRTI feed and settles each bin on the simple average
    of its final 60 seconds (the exact value Kalshi settles on). No DuckDB,
    so no separate capture_brti.py process is needed.

.PARAMETER DurationHours
    Hours to run (default 10 -> an overnight window). The runner breaks the
    poll loop at the deadline, runs a final settle pass, and prints a summary.

.PARAMETER SettleSource
    proxy | kalshi | brti (default brti). proxy = Binance 1m close (matches
    the backtest); kalshi = finalized market result; brti = live 60s average.

.PARAMETER PollInterval
    Seconds between scan cycles (default 30).

.PARAMETER MinEdgeCents
    Edge gate in cents (default 10 -- the sensitivity-sweep optimum).

.PARAMETER Size
    Contracts per paper entry (default 1).

.PARAMETER DisableShortBand
    Drop the 5-10 min pre-close band; trade ONLY the 30-60 min band.
    Default off (dual-band, matching the active runs). Day 8-9 finding:
    the short band was net-negative live and dropping it improved the
    backtest (+0.21 -> +0.28). Set this to launch the live A/B arm.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\launch_overnight_paper.ps1

.EXAMPLE
    # 14-hour window, proxy settlement (apples-to-apples with the backtest):
    powershell -ExecutionPolicy Bypass -File scripts\launch_overnight_paper.ps1 -DurationHours 14 -SettleSource proxy

.EXAMPLE
    # Live A/B arm: 30-60 min band only (the Day 8-9 candidate guard):
    powershell -ExecutionPolicy Bypass -File scripts\launch_overnight_paper.ps1 -DisableShortBand
#>
[CmdletBinding()]
param(
    [double]$DurationHours = 10,
    [ValidateSet("proxy", "kalshi", "brti")]
    [string]$SettleSource = "brti",
    [double]$PollInterval = 30,
    [double]$MinEdgeCents = 10,
    [int]$Size = 1,
    [switch]$DisableShortBand
)

$ErrorActionPreference = "Stop"

# --- Resolve repo root (parent of this script's directory) ---
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir

# --- Preflight: creds must exist, else the run dies on the first line ---
$envFile = Join-Path $RepoRoot ".env"
if (-not (Test-Path $envFile)) {
    Write-Error "No .env at $envFile -- copy .env.example and fill in creds."
    exit 1
}

# --- Locate uv (known install path, then PATH) ---
$uv = "C:\Users\Tulu\.local\bin\uv.exe"
if (-not (Test-Path $uv)) {
    $cmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($null -eq $cmd) {
        Write-Error "uv not found at $uv or on PATH."
        exit 1
    }
    $uv = $cmd.Source
}

# --- Output paths (timestamped so repeat launches never collide) ---
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$outDir = Join-Path $RepoRoot "data\paper_trades"
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
$tradeLog = Join-Path $outDir "overnight_$stamp.jsonl"
$consoleLog = Join-Path $outDir "overnight_$stamp.console.log"
$errLog = Join-Path $outDir "overnight_$stamp.err.log"
$metaFile = Join-Path $outDir "overnight_$stamp.meta.json"

$durationSeconds = [int]($DurationHours * 3600)

$pyArgs = @(
    "run", "python", "scripts/paper_trade_b_prefix.py",
    "--duration", "$durationSeconds",
    "--poll-interval", "$PollInterval",
    "--min-edge-cents", "$MinEdgeCents",
    "--settle-source", $SettleSource,
    "--size", "$Size",
    "--trade-log", $tradeLog
)
# Live A/B knob (Day 8-9 finding): drop the net-negative 5-10 min band.
# Default off, so an un-flagged launch matches the active dual-band runs.
if ($DisableShortBand) { $pyArgs += "--disable-short-band" }

Write-Host "Launching detached PAPER session (no real orders placed)..." -ForegroundColor Cyan

# Start-Process cannot redirect stdout + stderr to the SAME file, so they
# go to separate logs. -WindowStyle Hidden + -PassThru gives a detached
# process whose PID we capture for monitoring / stopping.
$proc = Start-Process -FilePath $uv -ArgumentList $pyArgs `
    -WorkingDirectory $RepoRoot `
    -RedirectStandardOutput $consoleLog `
    -RedirectStandardError $errLog `
    -WindowStyle Hidden -PassThru

# --- Persist run metadata for a later monitor/stop session ---
$meta = [ordered]@{
    pid              = $proc.Id
    started_utc      = (Get-Date).ToUniversalTime().ToString("o")
    duration_hours   = $DurationHours
    duration_seconds = $durationSeconds
    settle_source    = $SettleSource
    poll_interval    = $PollInterval
    min_edge_cents   = $MinEdgeCents
    size             = $Size
    disable_short_band = [bool]$DisableShortBand
    trade_log        = $tradeLog
    console_log      = $consoleLog
    err_log          = $errLog
    uv               = $uv
}
$meta | ConvertTo-Json | Out-File -FilePath $metaFile -Encoding utf8

# --- Report ---
Write-Host ""
Write-Host "  PID:         $($proc.Id)" -ForegroundColor Green
Write-Host "  Duration:    $DurationHours h ($durationSeconds s)"
Write-Host "  Settle:      $SettleSource"
Write-Host "  Time-bands:  $(if ($DisableShortBand) { '30-60min ONLY (short band dropped - A/B)' } else { '5-10min + 30-60min (default)' })"
Write-Host "  Trade log:   $tradeLog"
Write-Host "  Console log: $consoleLog"
Write-Host "  Errors log:  $errLog"
Write-Host "  Meta:        $metaFile"
Write-Host ""
Write-Host "Monitor (live tail of entries/settles + summary):" -ForegroundColor Cyan
Write-Host "  Get-Content -Wait -Tail 20 `"$consoleLog`""
Write-Host ""
Write-Host "Progress / PnL vs backtest (re-run any time, reads-only):" -ForegroundColor Cyan
Write-Host "  & `"$uv`" run python scripts/analyze_paper_session.py --log `"$tradeLog`""
Write-Host ""
Write-Host "Stop early (kills the uv + python tree):" -ForegroundColor Cyan
Write-Host "  taskkill /PID $($proc.Id) /T /F"
Write-Host ""
Write-Host "NOTE: keep this machine awake (disable sleep) for the full window," -ForegroundColor Yellow
Write-Host "      or run on an always-on VPS. Sleep pauses the process and drops" -ForegroundColor Yellow
Write-Host "      the BRTI stream (it reconnects on wake, but loses settle windows)." -ForegroundColor Yellow
