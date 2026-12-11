@echo off
rem Alpha Trader - convert the daily price-blocks post (a UTF-8 .txt file) into the blocks CSV.
rem Drag the .txt file onto this file, or:  blocks_from_text.bat today.txt [--date 2026-12-11] [--force]
rem The CSV is written to data\systems\price_blocks\blocks\blocks_<day>_channel.csv (pure file tool, no MT5).
setlocal
if "%~1"=="" (
  echo Usage: drag a .txt file onto this file, or: blocks_from_text.bat ^<file.txt^> [--date YYYY-MM-DD] [--force]
  pause
  exit /b 2
)
if not defined DEV_MODE set DEV_MODE=false
set PYTHONUTF8=1
set "SRC=%~f1"
shift /1
cd /d "%~dp0..\engine" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo engine\.venv not found - create the engine virtualenv first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m alpha_engine.tools.blocks_from_text "%SRC%" %1 %2 %3
pause
endlocal
