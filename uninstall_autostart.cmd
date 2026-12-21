@echo off
setlocal
set "VBS_PATH=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\CanvaStudentInviterWorker.vbs"
if exist "%VBS_PATH%" del /f /q "%VBS_PATH%"
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { ($_.CommandLine -like '*canva-inviter-repo*worker.py*') -or ($_.CommandLine -like '*canva-student-inviter*worker.py*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1
echo Removed startup launcher and stopped background worker.
