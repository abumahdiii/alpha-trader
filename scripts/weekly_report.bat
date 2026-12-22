@echo off
rem Alpha Trader - weekly unseen-week report of the price-blocks candidates (phase S.5), after every Friday.
rem No arguments = the last finished week. Extra options are passed through, e.g.:
rem   weekly_report.bat --search            (also run the strategy search on all ledger weeks)
rem   weekly_report.bat --week 2026-12-14 --dry-run
rem   weekly_report.bat --promote           (challenger becomes champion; max one change a week)
rem Cached bars and day block files only (no MT5). Report: data\systems\price_blocks\weekly\<week>\report.html
setlocal
if not defined DEV_MODE set DEV_MODE=false
set PYTHONUTF8=1
cd /d "%~dp0..\engine" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
  echo engine\.venv not found - create the engine virtualenv first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m alpha_engine.tools.weekly_report %*
pause
endlocal
