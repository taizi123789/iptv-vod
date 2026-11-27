param([switch]$Publish)

$ErrorActionPreference = 'Stop'
$taskName = 'GitHub Stream Catalogue'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$script = Join-Path $PSScriptRoot 'refresh.py'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Create the Python virtual environment and install requirements.txt before registering this task.'
}
if ($Publish) {
    git -C $PSScriptRoot remote get-url origin | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw 'Configure Git origin before enabling publication.'
    }
}

$arguments = '-X utf8 "{0}"' -f $script
if ($Publish) {
    $arguments += ' --publish'
}
$action = New-ScheduledTaskAction -Execute $python -Argument $arguments -WorkingDirectory $PSScriptRoot
$triggers = foreach ($hour in 2, 8, 14, 20) {
    New-ScheduledTaskTrigger -Daily -At ((Get-Date).Date.AddHours($hour).AddMinutes(15))
}
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $triggers `
    -Principal $principal -Settings $settings -Description 'Refresh locally verified stream playlists with Python and FFmpeg.' -Force
