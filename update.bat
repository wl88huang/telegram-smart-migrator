@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if /i "%~1"=="--git" (
    git pull --ff-only
    if errorlevel 1 exit /b 1
)
call install.bat
exit /b %errorlevel%
