@echo off
setlocal
cd /d "%~dp0"
if exist "runtime\python.exe" (
  runtime\python.exe -IB -X utf8 scripts\install.py wizard
  goto check
)
powershell.exe -NoProfile -File "%~dp0scripts\bootstrap.ps1"
:check
if errorlevel 1 (
  echo Installation failed. Check the error above.
  pause
  exit /b 1
)
