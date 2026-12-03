param(
    [string]$Distro = "Debian",
    [Parameter(Mandatory = $true)]
    [string]$LinuxRepo
)

$ErrorActionPreference = "Stop"
$wsl = Join-Path $env:WINDIR "System32\wsl.exe"
$windowsZone = (Get-TimeZone).Id
if ($windowsZone -ne "Romance Standard Time") {
    throw "Régler Windows sur le fuseau Paris/Bruxelles/Madrid (Romance Standard Time) avant d'installer les tâches."
}
if ($LinuxRepo -match "\s") {
    throw "LinuxRepo ne doit pas contenir d'espace afin de conserver une commande WSL non ambiguë."
}

# Read only the non-secret schedule values. This command never prints .env content.
$timesText = & $wsl --distribution $Distro --cd $LinuxRepo --exec .venv/bin/python -m src.automation print-times
if ($LASTEXITCODE -ne 0) {
    throw "Impossible de lire JOBPILOT_AUTOMATION_TIMES depuis l'environnement WSL."
}
$times = @($timesText -split "," | Where-Object { $_ -match '^([01]\d|2[0-3]):[0-5]\d$' })
if ($times.Count -eq 0) {
    throw "Aucune heure HH:MM valide n'a été trouvée."
}
$desiredNames = @($times | ForEach-Object { "JobPilotAI-Daily-" + $_.Replace(":", "") })
Get-ScheduledTask | Where-Object {
    $_.TaskName -Like "JobPilotAI-Daily-*" -and $desiredNames -notcontains $_.TaskName
} | Unregister-ScheduledTask -Confirm:$false

$principal = New-ScheduledTaskPrincipal `
    -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType Interactive `
    -RunLevel Limited
$currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -WakeToRun `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

foreach ($time in $times) {
    $taskName = "JobPilotAI-Daily-" + $time.Replace(":", "")
    $trigger = New-ScheduledTaskTrigger -Daily -At ([datetime]::ParseExact($time, "HH:mm", $null))
    $arguments = "--distribution $Distro --cd $LinuxRepo --exec .venv/bin/python -m src.automation run --trigger scheduled --scheduled-time $time"
    $action = New-ScheduledTaskAction -Execute $wsl -Argument $arguments
    Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
        -Settings $settings -Principal $principal -Description "JobPilot AI : pipeline quotidien WSL" -Force | Out-Null
    Write-Output "Tâche enregistrée : $taskName ($time, heure Windows locale)"
}

# Keep the private loopback dashboard alive for the signed-in Windows session.
$dashboardTaskName = "JobPilotAI-Dashboard-Startup"
$dashboardTrigger = New-ScheduledTaskTrigger -AtLogOn -User $currentUser
$dashboardAction = New-ScheduledTaskAction -Execute $wsl `
    -Argument "--distribution $Distro --cd $LinuxRepo --exec bash scripts/start_dashboard.sh"
$dashboardSettings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $dashboardTaskName -Action $dashboardAction `
    -Trigger $dashboardTrigger -Settings $dashboardSettings -Principal $principal `
    -Description "JobPilot AI : tableau de bord privé WSL au démarrage de session" -Force | Out-Null
Start-ScheduledTask -TaskName $dashboardTaskName
Write-Output "Tableau de bord enregistré et démarré : $dashboardTaskName (au démarrage de session Windows)"
