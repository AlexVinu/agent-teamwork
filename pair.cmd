@echo off
setlocal
set "base=%USERPROFILE%\.local\share\codex-teamwork"
set "runtime=%base%\venv\Scripts\python.exe"
if exist "%base%\runtime\python.exe" set "runtime=%base%\runtime\python.exe"
set "recover="
if exist "%base%\maintenance\stop" set "recover=1"
if exist "%base%\pending-install" set "recover=1"
if defined recover if exist "%base%\recover.py" (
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
