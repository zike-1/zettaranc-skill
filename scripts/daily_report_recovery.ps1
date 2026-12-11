# Run evening recovery retry only if the primary daily report task is not currently running.
$ErrorActionPreference = 'Stop'
$primary = Get-ScheduledTask -TaskName 'zettaranc 每日选股报告' -ErrorAction SilentlyContinue
if ($primary -and $primary.State -eq 'Running') { exit 0 }
$batch = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'daily_report.cmd')).FullName
& $batch retry
exit $LASTEXITCODE
