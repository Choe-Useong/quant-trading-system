@echo off
setlocal

rem Morning operations brief (read-only): last 24 hours of every live system to Telegram and mail.
rem Usage: run_morning_brief.cmd [dry-run]   (dry-run prints the brief, sends nothing, calls no LLM)
cd /d "%~dp0.."

set "LOG_DIR=%~dp0logs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"
set "LOG_FILE=%LOG_DIR%\morning_brief.log"
set "PYTHONIOENCODING=utf-8"

set "BRIEF_ARGS="
if /I "%~1"=="dry-run" set "BRIEF_ARGS=--dry-run"

for /f "usebackq delims=" %%I in (`powershell -NoProfile -Command "(Get-Date).ToString('yyyy-MM-dd HH:mm:ss')"`) do set "RUN_TS=%%I"
>> "%LOG_FILE%" echo ==================================================
>> "%LOG_FILE%" echo [%RUN_TS%] morning brief
py live_common\morning_brief.py %BRIEF_ARGS% >> "%LOG_FILE%" 2>&1
set "EXITCODE=%ERRORLEVEL%"
>> "%LOG_FILE%" echo [exit_code=%EXITCODE%]

endlocal & exit /b %EXITCODE%
