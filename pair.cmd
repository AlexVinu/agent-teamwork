@echo off
setlocal
set "base=%USERPROFILE%\.local\share\codex-teamwork"
if exist "%base%\runtime\python.exe" goto bundled
if not exist "%base%\venv\Scripts\python.exe" (
  echo Run Install.cmd first.
  exit /b 1
)
"%base%\venv\Scripts\python.exe" -IB -X utf8 "%base%\market\plugins\codex-pair\main.py" %*
exit /b %errorlevel%
:bundled
"%base%\runtime\python.exe" -IB -X utf8 "%base%\market\plugins\codex-pair\main.py" %*
