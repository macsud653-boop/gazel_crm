@echo off
setlocal
cd /d "%~dp0"
title GazelCRM - setup print service
echo.
echo === GazelCRM: podgotovka sluzhby pechati ===
echo.

rem --- 1. Proverka tokena ---
if not exist "sync_config.json" (
  echo [OSHIBKA] Net sync_config.json v etoy papke.
  echo           Snachala vstavy token v CRM: Nastroyki - Sinhronizaciya.
  goto :fail
)
set "TOKEN="
for /f "usebackq delims=" %%t in (`powershell -NoProfile -Command "(Get-Content -Raw 'sync_config.json' | ConvertFrom-Json).token"`) do set "TOKEN=%%t"
if not defined TOKEN goto tokenfail
if "%TOKEN:~0,4%" NEQ "y0__" goto tokenfail
echo [OK] Token iz sync_config.json nayden.
goto :step2
:tokenfail
echo [OSHIBKA] V sync_config.json net rabochego tokena (dolzhen nachinatsya s y0__).
echo           Vstavy token cherez CRM: Nastroyki - Sinhronizaciya, potom zapusti snova.
goto :fail

:step2
rem --- 2. Svezhiy pull_updates.py s diska ---
echo Poluchayu svezhiy pull_updates.py s diska...
set "HREF="
for /f "usebackq delims=" %%h in (`powershell -NoProfile -Command "$t=$args[0];try{(Invoke-RestMethod -Headers @{Authorization=('OAuth '+$t)} -Uri ('https://cloud-api.yandex.net/v1/disk/resources/download?path='+[uri]::EscapeDataString('disk:/gazel_crm/pull_updates.py'))).href}catch{''}" "%TOKEN%"`) do set "HREF=%%h"
if not defined HREF goto pullfail
curl -sS -L -o "pull_updates.py.new" "%HREF%"
if not exist "pull_updates.py.new" goto pullfail
move /y "pull_updates.py.new" "pull_updates.py" >nul
echo [OK] pull_updates.py obnovlen.
goto :step3
:pullfail
echo [OSHIBKA] Ne udalos skachat pull_updates.py s diska (net interneta ili token ustarel).
echo           Skachay ego vruchnuyu iz chata s Alisoy i zameni fail.
goto :fail

:step3
rem --- 3. Obnovlenie failov proekta ---
if exist "venv\Scripts\python.exe" (set "PY=venv\Scripts\python.exe") else (set "PY=python")
echo Zapuskaay obnovlenie failov (%PY% pull_updates.py)...
"%PY%" pull_updates.py

rem --- 4. Faily pechati ---
set "MISS="
if not exist "print_service.py" set "MISS=print_service.py"
if not exist "enable_print_autostart.bat" set "MISS=%MISS% enable_print_autostart.bat"
if defined MISS (
  echo [OSHIBKA] Ne skachalis faily: %MISS%
  echo           Skachay ih vruchnuyu iz chata s Alisoy v koren etoy papki.
  goto :fail
)
echo [OK] print_service.py i enable_print_autostart.bat na meste.

rem --- 5. Avtozapusk ---
set "VBS=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\GazelCRM_print_service.vbs"
call enable_print_autostart.bat
if exist "%VBS%" (
  echo [OK] Avtozapusk sluzhby propisan.
) else (
  echo [OSHIBKA] Ne udalos propisat avtozapusk.
  goto :fail
)

rem --- 6. Zapusk sluzhby, esli esche ne rabotaet ---
set "RUNNING=0"
for /f "usebackq delims=" %%c in (`powershell -NoProfile -Command "(Get-CimInstance Win32_Process | Where-Object CommandLine -match 'print_service' | Measure-Object).Count"`) do set "RUNNING=%%c"
if "%RUNNING%"=="0" (
  wscript "%VBS%"
  echo [OK] Sluzhba pechati zapushchena.
) else (
  echo [OK] Sluzhba pechati uzhe rabotaet.
)

echo.
echo === Gotovo ===
echo Teper v CRM nazhmi u lyubogo zakaz-naryada knopku [Servis] -
echo cherez 20-30 sekund list dolzhen vyyti iz printera.
echo Esli printera net v papeke - on zhdet; vklyuchi printer, i ono napetsya samo.
echo.
echo Pri skripte mozhno zapuskat mnogo raz: vse shagi idempotentny.
pause
exit /b 0

:fail
echo.
echo === Isprav osibki vyshe i zapusti skript esche raz ===
pause
exit /b 1
