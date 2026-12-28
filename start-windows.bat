@echo off
setlocal
cd /d "%~dp0"
where python.exe >nul 2>nul
if errorlevel 1 goto missing
python.exe -c "import sys,sqlite3; assert sys.version_info >= (3, 10)"
if errorlevel 1 goto missing
powershell.exe -NoProfile -File "%~dp0build-windows.ps1"
if errorlevel 1 goto failed
start "" "%~dp0WhatsAppVaultBeta.exe"
exit /b 0
:missing
echo Install Python 3.12 with python.exe on PATH or use the portable beta ZIP.
pause
exit /b 1
:failed
echo The build did not complete. Quit any running beta from the tray and try again.
pause
exit /b 1
