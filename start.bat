@echo off
setlocal
cd /d "%~dp0" || (pause & exit /b 1)
".venv\Scripts\python.exe" -X utf8 bot.py
set "result=%errorlevel%"
if not "%result%"=="0" pause
exit /b %result%
