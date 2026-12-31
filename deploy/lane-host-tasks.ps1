<#
.SYNOPSIS
  Registers two Task Scheduler tasks on the laptop, both at logon of the current user:
  "DragonOS lane-host" (dragonos lane-host) and "DragonOS bridge daemon" (dragonos bridge daemon).

.DESCRIPTION
  Run once from a normal (non-elevated) PowerShell. Safe to run again: each task is unregistered first.
  The tasks run hidden, with limited rights, through a PowerShell wrapper that calls the venv's dragonos.exe.
  The bridge task gets DRAGONOS_DESK_URL so the daemon talks to the box, not to a local desk.
  Save the lane host's token once beforehand with: dragonos lane-host --save-token

.PARAMETER DeskUrl
  The desk on the tailnet, for example http://100.x.y.z:8780 (the box's host and port).

.PARAMETER DragonExe
  Full path to dragonos.exe in the laptop's venv.
#>
param(
    [string]$DeskUrl = "http://100.x.y.z:8780",
    [string]$DragonExe = "$env:USERPROFILE\dragonos\.venv\Scripts\dragonos.exe"
)

$ErrorActionPreference = "Stop"
$user = "$env:USERDOMAIN\$env:USERNAME"

if (-not (Test-Path $DragonExe)) { Write-Warning "$DragonExe not found; the tasks are registered anyway." }

# The parts both tasks share.
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero)

function New-HiddenAction([string]$Command) {
    New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -Command `"$Command`""
}

foreach ($name in "DragonOS lane-host", "DragonOS bridge daemon") {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
    }
}

$laneAction = New-HiddenAction "& '$DragonExe' lane-host"
Register-ScheduledTask -TaskName "DragonOS lane-host" -Action $laneAction -Trigger $trigger -Principal $principal -Settings $settings | Out-Null

$bridgeAction = New-HiddenAction "`$env:DRAGONOS_DESK_URL='$DeskUrl'; & '$DragonExe' bridge daemon"
Register-ScheduledTask -TaskName "DragonOS bridge daemon" -Action $bridgeAction -Trigger $trigger -Principal $principal -Settings $settings | Out-Null

Write-Host "registered: DragonOS lane-host, DragonOS bridge daemon (start at next logon, or Start-ScheduledTask now)"
