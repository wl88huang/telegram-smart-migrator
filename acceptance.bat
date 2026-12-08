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
".venv\Scripts\python.exe" -m unittest discover -s tests -v
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m travel_migrator --self-check
if errorlevel 1 goto failed
if /i "%~1"=="cpu" (
    ".venv\Scripts\python.exe" -m travel_migrator --ocr-check CPU
    if errorlevel 1 goto failed
)
if /i "%~1"=="cuda" (
    ".venv\Scripts\python.exe" -m travel_migrator --ocr-check CUDA
    if errorlevel 1 goto failed
)
echo Local checks complete. Follow docs\ACCEPTANCE.zh-TW.md for Telegram and NAS checks.
exit /b 0
:failed
echo One or more acceptance checks failed.
pause
exit /b 1
