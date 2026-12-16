@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set PYTHONUNBUFFERED=1

if not exist ".venv\Scripts\python.exe" (
    echo Virtual environment not found. Creating .venv...
    py -m venv .venv 2>nul || python -m venv .venv
    if errorlevel 1 (
        echo Failed to create virtual environment. Install Python 3.11+ first.
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
    if errorlevel 1 (
        echo Failed to install dependencies.
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" bot.py
pause
