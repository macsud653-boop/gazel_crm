@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist dev_start.bat (
  echo [ОШИБКА] Запускай этот файл из папки проекта gazel_crm.
  pause
  exit /b 1
)
set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
set "VBS=%STARTUP_DIR%\GazelCRM_autostart.vbs"
> "%VBS%" echo Set WshShell = CreateObject("WScript.Shell")
>> "%VBS%" echo WshShell.Run """%~dp0dev_start.bat""", 0, False
echo.
echo Готово! GazelCRM будет запускаться сама при входе в Windows
echo (обновления кода и выгрузка базы на Диск выполняются автоматически).
echo.
echo Чтобы отключить автозапуск, удали файл:
echo   %VBS%
echo.
pause

