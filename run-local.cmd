@echo off
chcp 65001 >nul
echo =======================================================
echo   ATHAR (أثر) · Local-First Multi-Agent Debugger
echo =======================================================

REM Check if venv exists, if not create it
if not exist "venv" (
    echo Creating virtual environment...
    python -m venv venv
)

REM Activate virtual environment
call venv\Scripts\activate.bat

REM Install the package in editable mode via python -m (avoids unsigned .exe shims)
echo Installing Athar in editable mode...
python -m pip install -e .

REM Start the application via python -m (avoids unsigned .exe shims)
echo Starting Athar UI server on http://localhost:4173 ...
python -m athar.ui.app

pause
