@echo off
rem Usage: timed_shutdown.bat 30   (force shutdown after 30 minutes; run without argument to be asked)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0timed_shutdown.ps1" %*
