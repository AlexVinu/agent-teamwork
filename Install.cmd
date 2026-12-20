@echo off
setlocal
cd /d "%~dp0"
where py.exe >nul 2>nul
if errorlevel 1 (
  python.exe -I -X utf8 scripts\install.py wizard
) else (
  py.exe -3 -I -X utf8 scripts\install.py wizard
)
if errorlevel 1 (
  echo Check Python 3.13 or 3.14 x64, then retry.
  pause
  exit /b 1
)
