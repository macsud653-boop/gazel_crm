@echo off
chcp 65001 >nul
title GazelCRM - настройка gh CLI

echo === Настройка gh CLI для публикации релизов GazelCRM ===
echo.

where gh >nul 2>nul
if errorlevel 1 (
  echo gh CLI не найден. Пробую установить через winget...
  winget install --id GitHub.cli -e --accept-source-agreements --accept-package-agreements
  if errorlevel 1 (
    echo.
    echo winget недоступен. Открываю страницу релизов gh CLI:
    echo скачай и установи windows_amd64 msi, затем запусти setup_gh.bat снова.
    start "" "https://github.com/cli/cli/releases/latest"
    pause
    exit /b 0
  )
  rem Обновляем PATH для текущей сессии (типовые пути установки gh)
  set "PATH=%PATH%;%ProgramFiles%\GitHub CLI;%LOCALAPPDATA%\Programs\GitHub CLI"
  echo gh CLI установлен.
)

echo.
echo Проверяю авторизацию GitHub...
gh auth status >nul 2>nul
if errorlevel 1 (
  echo.
  echo Нужен вход в GitHub. Откроется браузер - войди под аккаунтом macsud653-boop.
  gh auth login --hostname github.com --git-protocol https --web
  if errorlevel 1 (
    echo.
    echo Вход не выполнен. Запусти setup_gh.bat ещё раз или выполни: gh auth login
    pause
    exit /b 1
  )
)

echo.
gh auth status
echo.
echo [ГОТОВО] gh CLI установлен и авторизован.
echo Теперь release.bat будет создавать и публиковать релизы сам.
pause
