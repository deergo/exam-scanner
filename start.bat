@echo off
echo.
echo ============================================================
echo  Exam Scanner - Setup and Launch
echo ============================================================
echo.

REM Check Python is available
python --version >nul 2>&1
if errorlevel 1 (
    echo ERROR: Python is not installed or not on PATH.
    echo Please install Python 3.10+ from https://python.org
    pause
    exit /b 1
)

REM Create virtual environment if it does not exist
if not exist ".venv\" (
    echo Creating virtual environment...
    python -m venv .venv
)

REM Activate virtual environment
call .venv\Scripts\activate.bat

REM Install / upgrade dependencies
echo.
echo Installing dependencies (this may take a few minutes on first run)...
pip install -q -r requirements.txt

echo.
echo Starting Exam Scanner at http://127.0.0.1:5000
echo Press Ctrl+C to stop.
echo.

python app.py

pause
