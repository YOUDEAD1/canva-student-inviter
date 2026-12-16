@echo off
setlocal
schtasks /End /TN "CanvaStudentInviterWorker" >nul 2>&1
schtasks /Delete /TN "CanvaStudentInviterWorker" /F
echo Removed CanvaStudentInviterWorker startup task.
