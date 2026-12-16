@echo off
cd /d "%~dp0"
where node >nul 2>nul || (echo Node.js belum terpasang. Instal Node.js LTS terlebih dahulu.& pause & exit /b 1)
if not exist node_modules (
  echo Menginstal komponen Baileys pertama kali...
  call npm install
  if errorlevel 1 (echo Instalasi gagal.& pause & exit /b 1)
)
node baileys_service.js
pause