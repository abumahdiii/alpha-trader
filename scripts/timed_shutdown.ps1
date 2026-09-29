param(
    [double]$Minutes,
    [switch]$DryRun
)

# Timed forced shutdown: after N minutes, force-close all apps/tasks and power off.
# Cancel any time with Ctrl+C. Use -DryRun to test the countdown without shutting down.

if (-not $PSBoundParameters.ContainsKey('Minutes')) {
    $raw = Read-Host 'Minutes until forced shutdown'
    if (-not [double]::TryParse($raw, [ref]$Minutes)) {
        Write-Host 'Invalid number.' -ForegroundColor Red
        exit 1
    }
}

if ($Minutes -le 0) {
    Write-Host 'Minutes must be greater than 0.' -ForegroundColor Red
    exit 1
}

$end = (Get-Date).AddMinutes($Minutes)
Write-Host ("System will be FORCE shut down at {0:HH:mm:ss}. Press Ctrl+C to cancel." -f $end) -ForegroundColor Yellow

try {
    while ($true) {
        $left = $end - (Get-Date)
        if ($left.TotalSeconds -le 0) { break }
        Write-Host -NoNewline ("`rTime left: {0:00}:{1:00}:{2:00}   " -f [math]::Floor($left.TotalHours), $left.Minutes, $left.Seconds)
        Start-Sleep -Seconds 1
    }
}
catch {
    Write-Host "`nCancelled." -ForegroundColor Green
    exit 0
}

Write-Host "`nShutting down now (forced)..." -ForegroundColor Red
if ($DryRun) {
    Write-Host '[DryRun] shutdown.exe /s /f /t 0 would run here.' -ForegroundColor Cyan
    exit 0
}

# /s = shutdown, /f = force-close running applications without warning, /t 0 = immediately
shutdown.exe /s /f /t 0
