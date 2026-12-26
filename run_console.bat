@echo off
rem MicDuck console mode: prints live status to this window. Keep this file ASCII only.
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"
".venv\Scripts\python.exe" main.py --console
echo.
echo MicDuck exited with code %ERRORLEVEL%
pause
