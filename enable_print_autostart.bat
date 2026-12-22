@echo off
setlocal
rem === GazelCRM: автозапуск службы печати (исправлено 22.12: кавычки в VBS) ===
rem Положи этот файл в КОРЕНЬ папки gazel_crm (рядом с dev_start.bat) и запусти.
chcp 1251 >nul

set "ROOT=%~dp0"
set "VBS=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\GazelCRM_print_service.vbs"

if not exist "%ROOT%print_service.py" (
    echo [ОШИБКА] Не найден print_service.py.
    echo Запусти этот bat из корня папки gazel_crm, рядом с dev_start.bat.
    pause
    exit /b 1
)
if not exist "%ROOT%venv\Scripts\python.exe" (
    echo [ОШИБКА] Нет venv\Scripts\python.exe - сначала запусти dev_start.bat.
    pause
    exit /b 1
)

> "%VBS%" echo Set WshShell = CreateObject("WScript.Shell")
>> "%VBS%" echo WshShell.Run """%ROOT%venv\Scripts\python.exe"" ""%ROOT%print_service.py""", 0, False

echo.
echo Готово! Служба печати будет запускаться сама при входе в Windows.
echo Файл: "%VBS%"
echo Журнал работы: print_service_log.txt
echo.
echo Чтобы отключить автозапуск, удали файл "%VBS%".
echo Чтобы запустить службу прямо сейчас - запусти GazelCRM_print_service.vbs
echo из автозагрузки двойным кликом (или venv\Scripts\python.exe print_service.py).
pause
