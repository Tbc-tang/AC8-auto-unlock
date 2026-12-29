@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
python "Unlock-Ace.py" %*
set "RC=%ERRORLEVEL%"
echo.
echo Exit code: %RC%
pause
exit /b %RC%
