@echo off
setlocal
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" scripts\build_zip.py
) else (
    py -3.12 scripts\build_zip.py
)
exit /b %errorlevel%
