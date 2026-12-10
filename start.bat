@echo off
setlocal
cd /d "%~dp0"

if not exist ".env" (
  copy ".env.example" ".env" >nul
  echo.
  echo  Created .env - put your BOT_TOKEN from @BotFather there, save the file
  echo  and run start.bat again. See README.md for details.
  echo.
  notepad ".env"
  exit /b 0
)

if not exist ".venv\Scripts\python.exe" (
  echo Creating virtual environment...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  if errorlevel 1 (
    echo Python 3.11+ not found. Install it from https://www.python.org/downloads/ and tick "Add to PATH".
    pause
    exit /b 1
  )
)
rem 1.5.1 (FA-26): the bot needs Python 3.11 or newer; an older one made the venv and failed later.
".venv\Scripts\python.exe" -c "import sys; sys.exit(sys.version_info < (3, 11))"
if errorlevel 1 (
  echo The bot needs Python 3.11 or newer. Install it from https://www.python.org/downloads/
  echo and tick "Add to PATH", then delete the .venv folder and run start.bat again.
  pause
  exit /b 1
)

call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt
if errorlevel 1 (
  echo Failed to install dependencies.
  pause
  exit /b 1
)

python launcher.py
pause
