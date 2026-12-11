# Install the evening recovery check beside the existing trading report task (zero-popup via wscript).
$ErrorActionPreference = 'Stop'
$primary = Get-ScheduledTask -TaskName 'zettaranc 每日选股报告'
$runner = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'run_hidden.vbs')).FullName
$batch = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'daily_report.cmd')).FullName
$recovery = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'daily_report_recovery.ps1')).FullName
if ($primary.Actions.Count -ne 1 -or $primary.Actions[0].Arguments -notlike "*$batch*") {
    throw "Daily task does not point to $batch"
}
$name = 'Zettaranc Report Recovery'
$taskPath = $primary.TaskPath
$description = 'Run the installed trading report only if the latest market close has not been published.'
$existing = Get-ScheduledTask -TaskName $name -TaskPath $taskPath -ErrorAction SilentlyContinue
if ($existing -and $existing.Description -ne $description) { throw "Task name already in use: $name" }
$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$runner`" `"powershell.exe`" `"-NoLogo`" `"-NoProfile`" `"-NonInteractive`" `"-ExecutionPolicy`" `"Bypass`" `"-WindowStyle`" `"Hidden`" `"-File`" `"$recovery`""
$days = 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'
$triggers = foreach ($at in '19:30', '21:30') {
    New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $at
}
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $name -TaskPath $taskPath -Action $action -Trigger $triggers -Settings $settings -Principal $primary.Principal -Description $description -Force
