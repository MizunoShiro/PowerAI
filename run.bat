@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "POWER_AI_DIR=%~dp0"
set "VENV_PYTHON=%POWER_AI_DIR%.venv\Scripts\python.exe"
set "REQUIREMENTS=%POWER_AI_DIR%backend\requirements.txt"
set "AGENT_SCRIPT=%POWER_AI_DIR%power_ai_agent.py"

if not exist "%POWER_AI_DIR%historian\battery-historian-win.exe" (
  echo ERROR: Battery Historian runtime was not found.
  echo   %POWER_AI_DIR%historian\battery-historian-win.exe
  pause
  exit /b 1
)

if exist "%VENV_PYTHON%" goto check_deps

echo [Power AI] Creating local Python environment...
where python >nul 2>&1
if not errorlevel 1 goto create_with_python
where py >nul 2>&1
if not errorlevel 1 goto create_with_py

echo ERROR: Python 3.10 or newer was not found.
pause
exit /b 1

:create_with_python
python -m venv "%POWER_AI_DIR%.venv"
if errorlevel 1 goto venv_failed
goto check_deps

:create_with_py
py -3 -m venv "%POWER_AI_DIR%.venv"
if errorlevel 1 goto venv_failed

:check_deps
"%VENV_PYTHON%" -c "import fastapi, uvicorn, multipart, numpy" >nul 2>&1
if not errorlevel 1 goto start_agent

echo [Power AI] Installing dependencies...
"%VENV_PYTHON%" -m pip install -r "%REQUIREMENTS%"
if errorlevel 1 goto pip_failed

:start_agent
echo [Power AI] Starting unified agent...
set "PYTHONUTF8=1"
set "PYTHONDONTWRITEBYTECODE=1"
"%VENV_PYTHON%" "%AGENT_SCRIPT%"
set "AGENT_EXIT=%ERRORLEVEL%"

if not "%AGENT_EXIT%"=="0" (
  echo.
  echo Power AI stopped with error %AGENT_EXIT%.
  pause
)
exit /b %AGENT_EXIT%

:venv_failed
echo ERROR: Failed to create the local Python environment.
pause
exit /b 1

:pip_failed
echo ERROR: Failed to install Power AI dependencies.
pause
exit /b 1
