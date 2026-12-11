# Install the 14:35 weekday pre-close inspection Windows Scheduled Task (zero-popup via wscript).
$ErrorActionPreference = 'Stop'
$runner = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'run_hidden.vbs')).FullName
$batch = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'preclose_check.cmd')).FullName
$name = 'Zettaranc 尾盘巡检 1435'
$description = '工作日 14:35 自动执行尾盘持仓与自选巡检（严格只读，无终端弹窗，不下单），日志落盘并支持飞书/PushPlus推送。'
$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$runner`" `"$batch`""
$days = 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At '14:35'
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Description $description -Force | Out-Null
Get-ScheduledTask -TaskName $name | Select-Object TaskName, State, @{n='Trigger';e={$_.Triggers.StartBoundary}}, @{n='Action';e={$_.Actions.Execute + ' ' + $_.Actions.Arguments}} | Format-List
