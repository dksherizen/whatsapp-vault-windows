@echo off
setlocal
cd /d "%~dp0"

if exist "%~dp0WhatsAppVault.exe" (
    start "" "%~dp0WhatsAppVault.exe"
    exit /b 0
)

where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw -m whatsapp_vault
    exit /b 0
)

python -m whatsapp_vault
