@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=%~dp0runtime\python.exe"
if not exist "%PY%" (
  echo [ERROR] runtime not found: %PY%
  pause
  exit /b 1
)
echo ============================================
echo   HuiCang NG  -  http://127.0.0.1:8766
echo   Login: root / (password printed on first launch)
echo   Close this window to stop the server.
echo ============================================
echo.
start "" http://127.0.0.1:8766
"%PY%" run.py
echo.
echo Server stopped.
pause >nul
