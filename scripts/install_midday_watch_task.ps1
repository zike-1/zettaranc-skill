# Install the 11:20 weekday morning 0AMV ignition observation task (zero-popup via wscript).
$ErrorActionPreference = 'Stop'
$runner = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'run_hidden.vbs')).FullName
$batch = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'midday_watch.cmd')).FullName
$name = 'Zettaranc 早盘0AMV观察 1120'
$description = '工作日 11:20 自动记录 0AMV 盘中冲高观察（只读不下单、无终端弹窗、严禁半场开香槟），供 14:35 尾盘巡检做防骗炮二次确认。'
$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$runner`" `"$batch`""
$days = 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At '11:20'
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Description $description -Force | Out-Null
Get-ScheduledTask -TaskName $name | Select-Object TaskName, State, @{n='Trigger';e={$_.Triggers.StartBoundary}}, @{n='Action';e={$_.Actions.Execute + ' ' + $_.Actions.Arguments}} | Format-List
