@echo off
cd /d "%~dp0"

where node >nul 2>nul
if errorlevel 1 if exist "%ProgramFiles%\nodejs\node.exe" set "PATH=%ProgramFiles%\nodejs;%PATH%"
where node >nul 2>nul || (
  echo Node.js LTS tidak ditemukan. Pasang Node.js lalu buka terminal baru.
  pause
  exit /b 1
)

if not exist .venv py -3 -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
if errorlevel 1 (
  echo Instalasi dependensi Python gagal.
  pause
  exit /b 1
)

where npm >nul 2>nul || if exist "%ProgramFiles%\nodejs\npm.cmd" set "PATH=%ProgramFiles%\nodejs;%PATH%"
where npm >nul 2>nul || (
  echo npm tidak ditemukan. Periksa instalasi Node.js.
  pause
  exit /b 1
)

if not exist node_modules (
  echo Memasang komponen Baileys...
  call npm install
  if errorlevel 1 (
    echo Instalasi Baileys gagal. Periksa koneksi internet.
    pause
    exit /b 1
  )
)

python main.py
pause