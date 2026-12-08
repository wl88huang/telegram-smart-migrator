@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Run install.bat first.
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m travel_migrator %*
if errorlevel 1 (
    echo Telegram Travel Migrator exited with an error.
    pause
    exit /b 1
)
