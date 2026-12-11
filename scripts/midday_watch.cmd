@echo off
chcp 65001 >nul
rem Weekday 11:20 morning 0AMV ignition watch (strictly read-only, anti-fakeout stage 1; never chase intraday).
setlocal
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
set REPORT_OUT_DIR=
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"REPORT_OUT_DIR=" .env 2^>nul`) do set REPORT_OUT_DIR=%%b
if defined REPORT_OUT_DIR (set "LOGDIR=%REPORT_OUT_DIR:/=\%\logs") else (set "LOGDIR=%~dp0..\data\logs")
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set TODAY=%%d
echo ===== %date% %time% midday-watch start >> "%LOGDIR%\%TODAY%-midday.log"
".venv\Scripts\python.exe" -m modules.cli preclose --phase midday --refresh-amv --push >> "%LOGDIR%\%TODAY%-midday.log" 2>&1
set "RC=%errorlevel%"
echo ===== %date% %time% midday-watch exit %RC% >> "%LOGDIR%\%TODAY%-midday.log"
endlocal & exit /b %RC%
