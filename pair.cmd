@echo off
setlocal DisableDelayedExpansion
set "base=%USERPROFILE%\.local\share\codex-teamwork"
set "runtime=%base%\venv\Scripts\python.exe"
if exist "%base%\runtime\python.exe" set "runtime=%base%\runtime\python.exe"
if exist "%base%\pending-install\runtime\absent" set "runtime=%base%\venv\Scripts\python.exe"
set "recover="
set "backup="
if exist "%base%\maintenance\stop" set "recover=1"
if exist "%base%\pending-install" set "recover=1"
if exist "%base%\pending-install\venv\old\Scripts\python.exe" set "backup=%base%\pending-install\venv\old\Scripts\python.exe"
if exist "%base%\pending-install\runtime\old\python.exe" set "backup=%base%\pending-install\runtime\old\python.exe"
set "RANDOM="
set "stage=bootstrap%RANDOM%%RANDOM%"
if defined recover if exist "%base%\recover.py" (
  if defined backup (
    rem Windows can lock either interpreter tree while its executable is in use.
    if exist "%base%\maintenance\%stage%" exit /b 1
    "%backup%" -IBS "%base%\recover.py" --bootstrap "%stage%"
    if errorlevel 1 exit /b 1
    if not exist "%base%\maintenance\%stage%\python.exe" exit /b 1
    "%base%\maintenance\%stage%\python.exe" -IBS "%base%\recover.py"
    if errorlevel 1 (
      rmdir /s /q "%base%\maintenance\%stage%"
      exit /b 1
    )
    rmdir /s /q "%base%\maintenance\%stage%"
  ) else (
    "%runtime%" -IBS "%base%\recover.py"
    if errorlevel 1 exit /b 1
  )
  if exist "%base%\pending-install" exit /b 1
  if exist "%base%\maintenance\stop" exit /b 1
  rem Recovery can restore an older launcher. Transfer control to it.
  "%base%\pair.cmd" %*
  exit /b 1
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
exit /b %errorlevel%
