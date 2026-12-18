@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PY=python"
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
"%PY%" -c "import starlette,uvicorn" 2>nul
if errorlevel 1 (
  echo Install Python 3.12 and run: python -m pip install -r requirements.txt
  pause
  exit /b 1
)
"%PY%" -m inbox local
if errorlevel 1 pause
