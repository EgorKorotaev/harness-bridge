@echo off
setlocal
set "ROOT=%~dp0"
if not exist "%ROOT%current" goto source
set /p HB_RELEASE=<"%ROOT%current"
set "RELEASE=%ROOT%versions\%HB_RELEASE%"
"%RELEASE%\runtime\python.exe" -E -s -B -X utf8 "%RELEASE%\app\cli.py" %*
exit /b %errorlevel%
:source
"%ROOT%.venv\Scripts\python.exe" -E -s -B -X utf8 "%ROOT%src\cli.py" %*
exit /b %errorlevel%
