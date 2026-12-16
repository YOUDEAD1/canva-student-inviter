@echo off
setlocal
set "APP_DIR=%~dp0"
if "%APP_DIR:~-1%"=="\" set "APP_DIR=%APP_DIR:~0,-1%"
set "PYTHONW=C:\Users\PC\AppData\Local\Programs\Python\Python312\pythonw.exe"
if not exist "%PYTHONW%" set "PYTHONW=pythonw.exe"

set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "VBS_PATH=%STARTUP_DIR%\CanvaStudentInviterWorker.vbs"

(
  echo Set WshShell = CreateObject("WScript.Shell"^)
  echo WshShell.CurrentDirectory = "%APP_DIR%"
  echo WshShell.Run """%PYTHONW%"" ""%APP_DIR%\worker.py""", 0, False
) > "%VBS_PATH%"

if errorlevel 1 (
    echo Failed to write startup launcher at "%VBS_PATH%".
    exit /b 1
)

echo Installed silent startup launcher: "%VBS_PATH%"
echo Starting background worker now...
wscript.exe "%VBS_PATH%"
echo Done. Worker is running silently and will auto-start on every Windows logon.
