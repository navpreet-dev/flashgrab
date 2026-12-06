@echo off
title FlashGrab engine
cd /d "%~dp0"
echo Starting the FlashGrab engine...

set "PY_CMD="
where py >nul 2>nul
if %errorlevel%==0 set "PY_CMD=py"
if not defined PY_CMD (
  where python >nul 2>nul
  if %errorlevel%==0 set "PY_CMD=python"
)

if not defined PY_CMD (
  echo.
  echo Python is not installed yet.
  echo Install it from https://www.python.org/downloads/
  echo ^(tick "Add python.exe to PATH" during setup^),
  echo then double-click this file again.
  goto keepopen
)

%PY_CMD% -c "import yt_dlp" >nul 2>nul
if not %errorlevel%==0 (
  echo Installing yt-dlp for platform downloads ^(one-time setup^)...
  %PY_CMD% -m pip install yt-dlp
)

rem open the tool in the default browser
start "" flashgrab.html
%PY_CMD% flashgrab-engine.py

:keepopen
echo.
echo Keep this window open while you use FlashGrab.
echo Closing it stops the engine.
pause
