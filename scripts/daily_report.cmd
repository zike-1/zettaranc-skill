@echo off
chcp 65001 >nul
rem Daily selection report: refresh 0AMV from Zhinanzhen, then generate HTML/JSON report for DSH workbench.
rem Invoked by Windows Task Scheduler on weekdays after close (e.g. 17:00), or manually.
setlocal
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
set REPORT_OUT_DIR=
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"REPORT_OUT_DIR=" .env 2^>nul`) do set REPORT_OUT_DIR=%%b
if defined REPORT_OUT_DIR (set "LOGDIR=%REPORT_OUT_DIR:/=\%\logs") else (set "LOGDIR=%~dp0..\data\logs")
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set TODAY=%%d
echo ===== %date% %time% start >> "%LOGDIR%\%TODAY%.log"
if /i "%~1"=="retry" goto retry
rem Sync latest daily bars (TDX official zip first, Tencent batch fallback) to DSH_HOME\daily-bars
".venv\Scripts\python.exe" -m modules.cli sync-daily >> "%LOGDIR%\%TODAY%.log" 2>&1
".venv\Scripts\python.exe" -m modules.cli report --refresh-amv --skip-if-current >> "%LOGDIR%\%TODAY%.log" 2>&1
set "REPORT_RC=%errorlevel%"
echo ===== %date% %time% report exit %REPORT_RC% >> "%LOGDIR%\%TODAY%.log"
rem EastMoney moneyflow snapshot (data\em_moneyflow.sqlite); independent of report
".venv\Scripts\python.exe" -m modules.cli moneyflow snapshot >> "%LOGDIR%\%TODAY%.log" 2>&1
echo ===== %date% %time% moneyflow exit %errorlevel% >> "%LOGDIR%\%TODAY%.log"
goto study
:retry
".venv\Scripts\python.exe" -m modules.cli report --skip-if-current >> "%LOGDIR%\%TODAY%.log" 2>&1
set "REPORT_RC=%errorlevel%"
echo ===== %date% %time% retry report exit %REPORT_RC% >> "%LOGDIR%\%TODAY%.log"
:study
".venv\Scripts\python.exe" -m modules.yellow_line_study >> "%LOGDIR%\%TODAY%.log" 2>&1
echo ===== %date% %time% yellow-line study exit %errorlevel% >> "%LOGDIR%\%TODAY%.log"
endlocal & exit /b %REPORT_RC%
