@echo off
REM Builds dist\LibreVNA_Sweep_Logger.exe (one file, no console window).
REM Needs Python 3.9 or newer from python.org with "tcl/tk and IDLE" ticked (the default).
setlocal
cd /d "%~dp0"

set "PY=python"
where py >nul 2>&1 && set "PY=py -3"

echo Running tests...
%PY% -m unittest discover tests || goto :fail

echo Creating build environment...
%PY% -m venv .venv || goto :fail
call .venv\Scripts\activate.bat || goto :fail
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt || goto :fail

echo Building...
pyinstaller --noconfirm --clean --onefile --windowed ^
  --name LibreVNA_Sweep_Logger ^
  --icon icon.ico --add-data "icon.ico;." ^
  librevna_logger.py || goto :fail

echo.
echo Done: %~dp0dist\LibreVNA_Sweep_Logger.exe
pause
exit /b 0

:fail
echo.
echo Build FAILED - see the messages above.
pause
exit /b 1
