@echo off
setlocal
set "APP_DIR=%~dp0"
set "PYTHONW=C:\Users\PC\AppData\Local\Programs\Python\Python312\pythonw.exe"
if not exist "%PYTHONW%" set "PYTHONW=pythonw.exe"

echo Registering Windows startup task "CanvaStudentInviterWorker" (runs silently in background on logon)...
schtasks /Create /TN "CanvaStudentInviterWorker" /TR "\"%PYTHONW%\" \"%APP_DIR%worker.py\"" /SC ONLOGON /RL LIMITED /F
if errorlevel 1 (
    echo Failed to register scheduled task.
    exit /b 1
)

echo Starting worker now in background...
schtasks /Run /TN "CanvaStudentInviterWorker"
echo Done. Worker will now start automatically whenever Windows turns on and you log in.
