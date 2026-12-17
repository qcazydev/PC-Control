@echo off
setlocal
cd /d "%~dp0"
if exist "PC-Control.exe" (
  start "" "PC-Control.exe"
  exit /b
)
if not exist ".venv\Scripts\python.exe" (
  py -3.12 -m venv .venv
  if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -c "import PIL.ImageGrab, psutil, tkinter"
if errorlevel 1 (
  echo Installing screenshot and monitoring dependencies...
  ".venv\Scripts\python.exe" -m pip install Pillow psutil
  if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" "PC-Control.pyw"
if errorlevel 1 goto failed
exit /b
:failed
echo Setup failed. Install Python 3.12 with tkinter from https://www.python.org/downloads/windows/
echo Internet access is required for the first setup. Check errors above.
pause
exit /b 1
