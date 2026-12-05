@echo off
setlocal

set "MODE=serve"
if /i "%~1"=="test" set "MODE=test"
if /i "%~1"=="batch" set "MODE=batch"
if not "%~1"=="" if /i not "%~1"=="start" if "%MODE%"=="serve" goto usage
if not "%~2"=="" goto usage

if "%MODE%"=="serve" (
    echo SmartInvoice runs at http://127.0.0.1:8080
    echo Keep this window open during the demo. Press Ctrl+C to stop.
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0code\run-offline.ps1" -Mode %MODE%
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" if "%~1"=="" pause
exit /b %EXIT_CODE%

:usage
echo Usage: Start-SmartInvoice.cmd [start^|test^|batch]
exit /b 2
