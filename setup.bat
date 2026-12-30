@echo off
cd /d "%~dp0"
REM Kept for older instructions and updates: the same install, without starting the app.
call .\install.bat /nolaunch %*
