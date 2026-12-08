@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Run install.bat first.
    pause
    exit /b 1
)
set "TTM_TORCH_INDEX=https://download.pytorch.org/whl/cpu"
if /i "%~1"=="cuda" set "TTM_TORCH_INDEX=https://download.pytorch.org/whl/cu130"
".venv\Scripts\python.exe" -m pip install --force-reinstall --no-deps "torch==2.14.1" "torchvision==0.29.1" --index-url "%TTM_TORCH_INDEX%"
if errorlevel 1 exit /b 1
".venv\Scripts\python.exe" -m pip install -r requirements-ocr.txt
if errorlevel 1 exit /b 1
echo Optional OCR installed. Models will be downloaded on first use.
