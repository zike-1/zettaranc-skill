# Switch existing Zettaranc scheduled tasks to zero-popup wscript launcher while keeping triggers and principal intact.
$ErrorActionPreference = 'Stop'
$runner = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'run_hidden.vbs')).FullName
$dailyBatch = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'daily_report.cmd')).FullName
$precloseBatch = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'preclose_check.cmd')).FullName
$recoveryScript = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'daily_report_recovery.ps1')).FullName

$updates = @(
    @{
        Name = 'zettaranc 每日选股报告'
        Action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$runner`" `"$dailyBatch`""
    },
    @{
        Name = 'Zettaranc 尾盘巡检 1435'
        Action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$runner`" `"$precloseBatch`""
    },
    @{
        Name = 'Zettaranc Report Recovery'
        Action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument "//B //Nologo `"$runner`" `"powershell.exe`" `"-NoLogo`" `"-NoProfile`" `"-NonInteractive`" `"-ExecutionPolicy`" `"Bypass`" `"-WindowStyle`" `"Hidden`" `"-File`" `"$recoveryScript`""
    }
)

foreach ($u in $updates) {
    $task = Get-ScheduledTask -TaskName $u.Name -ErrorAction SilentlyContinue
    if (-not $task) {
        Write-Host "SKIP (not found): $($u.Name)"
        continue
    }
    Set-ScheduledTask -TaskName $u.Name -TaskPath $task.TaskPath -Action $u.Action | Out-Null
    $after = Get-ScheduledTask -TaskName $u.Name -TaskPath $task.TaskPath
    Write-Host "UPDATED: $($after.TaskName) => $($after.Actions[0].Execute) $($after.Actions[0].Arguments)"
}
