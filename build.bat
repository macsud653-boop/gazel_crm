set DISABLE_SQLALCHEMY_CEXT_RUNTIME=1
@echo off
call venv\Scripts\activate
taskkill /f /im GazelCRM.exe >nul 2>&1
pyinstaller --icon="app\static\icon.ico" --noconfirm --onedir --windowed --name "GazelCRM" --add-data "app/templates;app/templates" --add-data "app/static;app/static" desktop.py
copy /Y sync_config.json dist\GazelCRM\sync_config.json >nul 2>&1
echo.
echo === Сборка готова! Теперь открой setup.iss и нажми Ctrl+F9 ===
pause