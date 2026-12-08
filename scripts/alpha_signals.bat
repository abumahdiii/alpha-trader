@echo off
rem Alpha Trader - local signals UI of the price-blocks live suggestions (signal-only, 127.0.0.1 only).
rem Opens http://127.0.0.1:8765/ in the default browser. Close this window or press Ctrl+C to stop.
rem Extra arguments are passed through, e.g.  alpha_signals.bat --port 8766 --no-browser
setlocal
if not defined DEV_MODE set DEV_MODE=false
set PYTHONUTF8=1
cd /d "%~dp0..\engine" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo engine\.venv not found - create the engine virtualenv first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m alpha_engine.tools.signals_ui %*
if errorlevel 1 pause
endlocal
