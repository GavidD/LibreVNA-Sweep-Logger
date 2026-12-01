@echo off
REM Builds LibreVNA_Sweep_Logger.exe (single file, no console) with PyInstaller.
REM Needs Python 3.9+ from python.org (tick "tcl/tk and IDLE" - it is on by default).
setlocal
cd /d "%~dp0"

set "PY=python"
where py >nul 2>&1 && set "PY=py -3"

echo Creating build environment...
%PY% -m venv .venv || goto :fail
call .venv\Scripts\activate.bat || goto :fail
python -m pip install --upgrade pip >nul
python -m pip install pyinstaller || goto :fail

echo Building...
pyinstaller --noconfirm --clean --onefile --windowed ^
  --name LibreVNA_Sweep_Logger ^
  --icon icon.ico --add-data "icon.ico;." ^
  librevna_logger.py || goto :fail

echo.
echo Done:  %~dp0dist\LibreVNA_Sweep_Logger.exe
pause
exit /b 0

:fail
echo.
echo Build FAILED - see messages above.
pause
exit /b 1
