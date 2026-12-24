@echo off
setlocal

set "PYTHONUTF8=1"

cd /d "%~dp0.."

rem Args: [profile_json] [system_label] [export-query]
rem  system_label (default "KR ETF") names the Telegram alert; any other label also gets its own log file.
rem  export-query rebuilds data\kr_stocks\query after a successful update.
set "PROFILE_JSON=%~1"
if "%PROFILE_JSON%"=="" set "PROFILE_JSON=%~dp0configs\kr_etf_cat24_rank9_top2_w8020_breadth45_isa.json"
set "SYSTEM_LABEL=%~2"
if "%SYSTEM_LABEL%"=="" set "SYSTEM_LABEL=KR ETF"
set "POST_STEP=%~3"

set "LOG_DIR=%~dp0.cache\logs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"
set "LOG_FILE=%LOG_DIR%\run_kr_stock_update_cache.log"
if /i not "%SYSTEM_LABEL%"=="KR ETF" set "LOG_FILE=%LOG_DIR%\run_kr_stock_update_cache_%SYSTEM_LABEL: =_%.log"

for /f "usebackq delims=" %%I in (`powershell -NoProfile -Command "(Get-Date).ToString('yyyy-MM-dd HH:mm:ss')"`) do set "RUN_TS=%%I"

>> "%LOG_FILE%" echo ==================================================
>> "%LOG_FILE%" echo [%RUN_TS%] task=update_cache
>> "%LOG_FILE%" echo profile_json=%PROFILE_JSON%
py kr_stock_live\data\update_cache.py --profile-json "%PROFILE_JSON%" >> "%LOG_FILE%" 2>&1
set "EXITCODE=%ERRORLEVEL%"
>> "%LOG_FILE%" echo [exit_code=%EXITCODE%]
if "%EXITCODE%"=="0" if /i "%POST_STEP%"=="export-query" (
    >> "%LOG_FILE%" echo task=export_query_tables
    py scripts\kr_stocks\export_kr_query_tables.py >> "%LOG_FILE%" 2>&1
    call set "EXITCODE=%%ERRORLEVEL%%"
    >> "%LOG_FILE%" call echo [export_exit_code=%%EXITCODE%%]
)
py live_common\notify_task_result.py --system-label "%SYSTEM_LABEL%" --task-label "cache_update" --exit-code %EXITCODE% --run-ts "%RUN_TS%" --log-file "%LOG_FILE%" >> "%LOG_FILE%" 2>&1
set "NOTIFY_EXITCODE=%ERRORLEVEL%"
>> "%LOG_FILE%" echo [notify_exit_code=%NOTIFY_EXITCODE%]
>> "%LOG_FILE%" echo.

rem Only the KR stock query export feeds the private dashboard.
rem Keep cache notifications independent of website availability.
if not "%EXITCODE%"=="0" goto :done
if /i not "%POST_STEP%"=="export-query" goto :done
if /i not "%SYSTEM_LABEL%"=="KR Stock" goto :done
>> "%LOG_FILE%" echo task=publish_kr_site
py "%~dp0..\..\kr-proto\tools\publish_site.py" --refresh >> "%LOG_FILE%" 2>&1
set "EXITCODE=%ERRORLEVEL%"
>> "%LOG_FILE%" echo [site_exit_code=%EXITCODE%]

:done
endlocal & exit /b %EXITCODE%
