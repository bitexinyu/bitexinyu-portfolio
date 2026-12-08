@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" set "PY=%~dp0_core\runtime\python.exe"
set "TOOL=%~dp0tools\tidy_layout.py"
if not exist "%TOOL%" set "TOOL=%~dp0_core\tools\tidy_layout.py"
if not exist "%PY%" (
  echo [ERROR] Python runtime not found
  pause
  exit /b 1
)
if not exist "%TOOL%" (
  echo [ERROR] tidy_layout.py not found
  pause
  exit /b 1
)
"%PY%" "%TOOL%"
echo.
pause
if exist "%~dp0_core\tools\tidy_layout.py" move /y "%~f0" "%~dp0_core\relayout.bat" >nul 2>&1
