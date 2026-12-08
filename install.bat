@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" goto dependencies
py -3.12 -c "import struct; assert struct.calcsize('P') == 8" >nul 2>&1
if not errorlevel 1 goto create
where winget >nul 2>&1
if errorlevel 1 goto prerequisite
winget install --exact --id Python.Python.3.12 --source winget --scope user --accept-source-agreements --accept-package-agreements
if errorlevel 1 goto prerequisite
if exist "%LocalAppData%\Programs\Python\Python312\python.exe" (
    "%LocalAppData%\Programs\Python\Python312\python.exe" -m venv .venv
    if errorlevel 1 goto failed
    goto dependencies
)
:create
py -3.12 -m venv .venv
if errorlevel 1 goto prerequisite
:dependencies
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check --upgrade "pip>=26.2.2"
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto failed
echo Installation completed. Run start.bat.
exit /b 0
:prerequisite
echo Install 64-bit Python 3.12 from python.org and reopen install.bat.
:failed
echo Installation did not complete.
pause
exit /b 1
