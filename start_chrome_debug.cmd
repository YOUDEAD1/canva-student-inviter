@echo off
setlocal
set "PROFILE_DIR=%~dp0canva_chrome_profile"
if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"

echo Starting Google Chrome with remote debugging on port 9222...
echo Profile directory: %PROFILE_DIR%
echo Log in to Canva in this window, then run:
echo   py -3.12 run.py --cdp-url http://127.0.0.1:9222 student@school.edu

start "" "C:\Program Files\Google\Chrome\Application\chrome.exe" --remote-debugging-port=9222 --user-data-dir="%PROFILE_DIR%" "https://www.canva.com/settings/people"
