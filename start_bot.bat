@echo off
setlocal
cd /d "%~dp0"
title team-telegram-bot

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] No virtual environment found.
    echo         Create it with:  py -3.12 -m venv .venv
    echo         Then install:    .venv\Scripts\python.exe -m pip install -r requirements.txt
    echo.
    pause
    exit /b 1
)

if not exist ".env" (
    echo [ERROR] No .env file found.
    echo         Copy .env.example to .env and fill in TELEGRAM_BOT_TOKEN and GROUP_CHAT_ID.
    echo.
    pause
    exit /b 1
)

rem Telegram allows one poller per token, so refuse to start a second copy.
tasklist /fi "imagename eq python.exe" 2>nul | find /i "python.exe" >nul
if not errorlevel 1 (
    echo [WARNING] A python.exe is already running - possibly this bot.
    echo           Running two copies makes both fail with a Conflict error.
    echo.
    choice /c YN /n /m "Start anyway? [Y/N] "
    if errorlevel 2 (
        echo Cancelled.
        pause
        exit /b 0
    )
)

echo Starting bot... press Ctrl+C to stop.
echo.
".venv\Scripts\python.exe" main.py
set "EXITCODE=%ERRORLEVEL%"

echo.
if "%EXITCODE%"=="0" (
    echo Bot stopped cleanly.
) else if "%EXITCODE%"=="2" (
    echo Token rejected - put a fresh one in .env. See the message above.
) else if "%EXITCODE%"=="3" (
    echo Could not reach Telegram - check your connection.
) else if "%EXITCODE%"=="4" (
    echo Another copy of the bot is already running. Close it and try again.
) else (
    echo Bot exited with code %EXITCODE% - see the message above or logs\bot.log
)
pause
endlocal
