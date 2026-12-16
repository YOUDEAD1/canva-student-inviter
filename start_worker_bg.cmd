@echo off
setlocal
set "APP_DIR=%~dp0"
set "PYTHONW=C:\Users\PC\AppData\Local\Programs\Python\Python312\pythonw.exe"
if not exist "%PYTHONW%" set "PYTHONW=pythonw.exe"
start "" /B "%PYTHONW%" "%APP_DIR%worker.py"
echo Worker started in background. Check logs\worker.log for activity.
