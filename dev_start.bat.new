@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist desktop.py (
  echo [ОШИБКА] Запускай этот файл из папки проекта gazel_crm.
  pause
  exit /b 1
)
if exist dev_start.bat.new (
  copy /y dev_start.bat.new dev_start.bat >nul
  del /q dev_start.bat.new >nul 2>nul
  echo Запускщик dev_start.bat обновлён — перезапусти его для применения.
  pause
  exit /b 0
)
set PY=venv\Scripts\python.exe
if not exist venv\Scripts\python.exe set PY=python
echo Проверяю обновления с Яндекс Диска...
%PY% pull_updates.py
echo.
echo Запускаю GazelCRM...
%PY% desktop.py
if errorlevel 1 (
  echo.
  echo [ОШИБКА] Приложение завершилось с ошибкой. Смотри текст выше.
  pause
)
