@echo off
chcp 65001 >nul
cd /d "%~dp0"
set VER=%1
if "%VER%"=="" set /p VER="Введите версию релиза (например 1.5.8): "
if "%VER%"=="" (
  echo Версия не указана - отмена.
  pause
  exit /b 1
)
if not exist venv\Scripts\python.exe (
  echo [ОШИБКА] venv не найден в папке проекта.
  pause
  exit /b 1
)
echo === Шаг 1/3: сборка приложения и установщика v%VER% ===
venv\Scripts\python.exe build_release_v156.py %VER%
if errorlevel 1 (
  echo [ОШИБКА] Сборка не удалась.
  pause
  exit /b 1
)
if not exist installer\GazelCRM_Setup.exe (
  echo [ОШИБКА] installer\GazelCRM_Setup.exe не найден.
  pause
  exit /b 1
)
echo.
echo === Шаг 2/3: коммит и push в GitHub ===
where git >nul 2>nul
if errorlevel 1 (
  echo [ПРЕДУПРЕЖДЕНИЕ] git не найден — пропускаю commit/push.
  goto publish
)
git add -A
git commit -m "Release v%VER%"
if errorlevel 1 echo [ИНФО] Коммит не создан, продолжаю.
git tag v%VER% 2>nul
git push
if errorlevel 1 (
  echo [ПРЕДУПРЕЖДЕНИЕ] git push не удался — проверь remote.
  goto publish
)
git push origin v%VER%
echo.
:publish
set REPO=macsud653-boop/GITHUB_REPO_GAZEL
echo === Шаг 3/3: публикация релиза в %REPO% ===
where gh >nul 2>nul
if errorlevel 1 (
  echo gh CLI не найден. Открываю страницу нового релиза —
  echo приложи файл installer\GazelCRM_Setup.exe и нажми Publish.
  start "" "https://github.com/macsud653-boop/GITHUB_REPO_GAZEL/releases/new?tag=v%VER%"
  pause
  exit /b 0
)
gh release view v%VER% --repo %REPO% >nul 2>nul
if errorlevel 1 goto create_release
set /p REDO="Релиз v%VER% уже существует. Удалить и пересоздать? (y/n): "
if /i not "%REDO%"=="y" (
  echo Релиз оставлен как есть.
  pause
  exit /b 0
)
gh release delete v%VER% --repo %REPO% --yes
:create_release
gh release create v%VER% --repo %REPO% installer\GazelCRM_Setup.exe --title "GazelCRM v%VER%" --notes "Обновление v%VER%"
if errorlevel 1 (
  echo [ПРЕДУПРЕЖДЕНИЕ] gh не смог создать релиз — публикую вручную.
  start "" "https://github.com/macsud653-boop/GITHUB_REPO_GAZEL/releases/new?tag=v%VER%"
  pause
  exit /b 0
)
echo.
echo [ГОТОВО] Релиз v%VER% опубликован в GITHUB_REPO_GAZEL — установленные копии увидят обновление.
pause
