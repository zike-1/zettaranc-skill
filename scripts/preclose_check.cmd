@echo off
chcp 65001 >nul
rem Weekday 14:35 pre-close inspection (strictly read-only, no orders).
setlocal
cd /d "%~dp0.."
set PYTHONIOENCODING=utf-8
set REPORT_OUT_DIR=
for /f "usebackq tokens=1,* delims==" %%a in (`findstr /b /c:"REPORT_OUT_DIR=" .env 2^>nul`) do set REPORT_OUT_DIR=%%b
if defined REPORT_OUT_DIR (set "LOGDIR=%REPORT_OUT_DIR:/=\%\logs") else (set "LOGDIR=%~dp0..\data\logs")
if not exist "%LOGDIR%" mkdir "%LOGDIR%"
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyy-MM-dd"') do set TODAY=%%d
echo ===== %date% %time% preclose start >> "%LOGDIR%\%TODAY%-preclose.log"
".venv\Scripts\python.exe" -m modules.cli preclose --phase preclose --refresh-amv --push >> "%LOGDIR%\%TODAY%-preclose.log" 2>&1
set "RC=%errorlevel%"
echo ===== %date% %time% preclose exit %RC% >> "%LOGDIR%\%TODAY%-preclose.log"
endlocal & exit /b %RC%
