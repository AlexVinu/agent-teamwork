@echo off
setlocal
set "base=%USERPROFILE%\.local\share\codex-teamwork"
set "runtime=%base%\venv\Scripts\python.exe"
if exist "%base%\runtime\python.exe" set "runtime=%base%\runtime\python.exe"
if exist "%base%\maintenance\stop" if exist "%base%\recover.py" (
  "%runtime%" -IB "%base%\recover.py"
  if errorlevel 1 exit /b 1
)
if exist "%base%\runtime\python.exe" goto bundled
if not exist "%base%\venv\Scripts\python.exe" (
  echo Run Install.cmd first.
  exit /b 1
)
"%base%\venv\Scripts\python.exe" -IB -X utf8 "%base%\market\plugins\codex-pair\main.py" %*
exit /b %errorlevel%
:bundled
"%base%\runtime\python.exe" -IB -X utf8 "%base%\market\plugins\codex-pair\main.py" %*
