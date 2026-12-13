@echo off
setlocal
py -3 -m venv .venv
if errorlevel 1 exit /b 1
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if not exist .env copy .env.example .env

echo.
echo Setup complete.
echo 1. Install FFmpeg if needed: winget install --id Gyan.FFmpeg -e
echo 2. Open .env and paste DISCORD_TOKEN and optionally DEV_GUILD_ID.
echo 3. Run start.bat
pause
