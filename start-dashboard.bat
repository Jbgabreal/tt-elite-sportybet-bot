@echo off
REM Start the local TT Elite SportyBet dashboard (http://127.0.0.1:8000)
REM Uses the project virtualenv Python so Bukola can double-click this on Windows.

setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo ERROR: .venv not found. Create it first:
  echo   python -m venv .venv
  echo   .venv\Scripts\activate
  echo   pip install -r requirements.txt
  echo   playwright install chromium
  echo.
  pause
  exit /b 1
)

echo Starting TT Elite dashboard at http://127.0.0.1:8000 ...
echo Close this window to stop the dashboard.
echo.
".venv\Scripts\python.exe" -m tt_elite_bot --web --host 127.0.0.1 --port 8000
set EXITCODE=%ERRORLEVEL%
if not "%EXITCODE%"=="0" (
  echo.
  echo Dashboard exited with error code %EXITCODE%.
  echo If Chromium failed to start, close other bot browser windows and retry.
  echo.
  pause
)
endlocal
exit /b %EXITCODE%
