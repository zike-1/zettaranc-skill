# Install the evening recovery check beside the existing trading report task.
$ErrorActionPreference = 'Stop'
$primary = Get-ScheduledTask -TaskName 'zettaranc 每日选股报告'
$batch = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'daily_report.cmd')).FullName
if ($primary.Actions.Count -ne 1 -or $primary.Actions[0].Arguments -notlike "*$batch*") {
    throw "Daily task does not point to $batch"
}
$name = 'Zettaranc Report Recovery'
$taskPath = $primary.TaskPath
$description = 'Run the installed trading report only if the latest market close has not been published.'
$existing = Get-ScheduledTask -TaskName $name -TaskPath $taskPath -ErrorAction SilentlyContinue
if ($existing -and $existing.Description -ne $description) { throw "Task name already in use: $name" }
$escaped = $batch.Replace("'", "''")
$command = "if ((Get-ScheduledTask -TaskName 'zettaranc 每日选股报告').State -eq 'Running') { exit 0 }; & '$escaped' retry; exit " + '$LASTEXITCODE'
$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ("-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -Command `"$command`"")
$days = 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'
$triggers = foreach ($at in '19:30', '21:30') {
    New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $at
}
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $name -TaskPath $taskPath -Action $action -Trigger $triggers -Settings $settings -Principal $primary.Principal -Description $description -Force
