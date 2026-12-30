@echo off
setlocal
title Edge GEX Lab Install
cd /d "%~dp0"
REM One double-click: installs what is missing (asks first), sets up, adds a desktop shortcut, then starts the app.
REM   install.bat /nolaunch   set up without starting the app
REM The setup runs as a PowerShell script from this folder; the execution policy flag applies to that one run only.
set "LAUNCH=1"
set "ARGS="
:args
if "%~1"=="" goto run
if /i "%~1"=="/nolaunch" (set "LAUNCH=0") else (set "ARGS=%ARGS% %1")
shift
goto args
:run
if not exist "tools\install.ps1" (
    echo This folder is missing tools\install.ps1. If you opened the zip without extracting it, right-click
    echo the zip, choose Extract All, and run install.bat from the extracted folder.
    pause
    exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "tools\install.ps1" %ARGS%
if %errorlevel% neq 0 goto fail
if "%LAUNCH%"=="0" (
    echo Start the app with the Edge GEX Lab shortcut or launch.bat.
    pause
    exit /b 0
)
echo.
echo Starting Edge GEX Lab...
call .\launch.bat
exit /b 0

:fail
echo.
echo Install stopped. Fix the problem above and run install.bat again; finished steps are skipped.
pause
exit /b 1
