@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
cd /d "%~dp0"
title BiliMusic

echo.
echo   BiliMusic Downloader Pro - Bilibili audio to MP3 tagger
echo   Starting local server, please wait...
echo.

set "PYEXE="

rem ---- 1) python in PATH (must be real Python 3) ----
for /f "delims=" %%V in ('python -c "import sys;print(sys.version_info[0])" 2^>nul') do (
  if "%%V"=="3" set "PYEXE=python"
)

rem ---- 2) Windows py launcher ----
if not defined PYEXE (
  for /f "delims=" %%V in ('py -3 -c "import sys;print(sys.version_info[0])" 2^>nul') do (
    if "%%V"=="3" set "PYEXE=py -3"
  )
)

rem ---- 3) common install locations ----
if not defined PYEXE (
  for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%~fD\python.exe" if not defined PYEXE set "PYEXE=%%~fD\python.exe"
  )
)
if not defined PYEXE (
  for /d %%D in ("C:\Python3*") do (
    if exist "%%~fD\python.exe" if not defined PYEXE set "PYEXE=%%~fD\python.exe"
  )
)
if not defined PYEXE (
  for /d %%D in ("%ProgramFiles%\Python3*") do (
    if exist "%%~fD\python.exe" if not defined PYEXE set "PYEXE=%%~fD\python.exe"
  )
)

if not defined PYEXE (
  echo   [ERROR] Python not found.
  echo.
  echo   Please install Python 3.8+ from: https://www.python.org/downloads/
  echo   Remember to tick "Add Python to PATH" during installation.
  echo.
  start "" "https://www.python.org/downloads/"
  pause
  exit /b 1
)

%PYEXE% "start.py"

if errorlevel 1 (
  echo.
  echo   [ERROR] Program exited with an error. Please report the message above.
  pause
)
endlocal
