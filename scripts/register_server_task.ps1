<#
Alpha Trader - register the signals page as a Windows Task Scheduler task on a VPS (P7).
The task starts the page at boot (before any login), restarts it after a crash, and runs it as the given account.

NOT run automatically by anything. Read .claude/wiki/knowledge/server-deploy.md first, then, in an elevated
PowerShell on the server:

    powershell -ExecutionPolicy Bypass -File scripts\register_server_task.ps1 -WhatIf        (show only)
    powershell -ExecutionPolicy Bypass -File scripts\register_server_task.ps1 -User ".\alpha"
    powershell -ExecutionPolicy Bypass -File scripts\register_server_task.ps1 -Remove        (unregister)

Before the first start: an admin account must exist (python -m alpha_engine.tools.users create-admin), and for a
public address SIGNALS_UI_HOST + SIGNALS_UI_SSL_CERTFILE / SIGNALS_UI_SSL_KEYFILE must be in .env (or keep
127.0.0.1 behind Caddy). The page refuses to start otherwise. No path below is fixed: everything is derived from
this script's own folder (<repo>\scripts) unless given.
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$TaskName = "AlphaTraderSignals",
    [string]$User = "SYSTEM",
    [string]$RepoRoot = (Split-Path -Parent $PSScriptRoot),
    [int]$Port = 8765,
    [switch]$Remove
)
$ErrorActionPreference = "Stop"

if ($Remove) {
    if ($PSCmdlet.ShouldProcess($TaskName, "Unregister-ScheduledTask")) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    return
}

$engine = Join-Path $RepoRoot "engine"
$python = Join-Path $engine ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "engine\.venv not found under $RepoRoot - create the engine virtualenv first." }

# DEV_MODE off, UTF-8 console; --no-browser / --no-toast: nobody is logged in on the server
$command = "/c set DEV_MODE=false&& set PYTHONUTF8=1&& cd /d `"$engine`" && `"$python`" -m alpha_engine.tools.signals_ui --port $Port --no-browser --no-toast >> `"$RepoRoot\data\signals_ui_server.log`" 2>&1"
$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument $command -WorkingDirectory $engine
$trigger = New-ScheduledTaskTrigger -AtStartup
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
if ($User -eq "SYSTEM") {
    $principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Limited
} else {
    $principal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited
}

Write-Host "Task      : $TaskName"
Write-Host "Runs      : cmd.exe $command"
Write-Host "As        : $User (at startup, restart every minute on failure)"
if ($PSCmdlet.ShouldProcess($TaskName, "Register-ScheduledTask")) {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
        -Principal $principal -Description "Alpha Trader signals page (P7)" -Force | Out-Null
    Write-Host "Registered. Start now with: Start-ScheduledTask -TaskName $TaskName"
}
