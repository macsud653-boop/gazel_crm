@echo off
chcp 65001 >nul
title GazelCRM - исправление прокси (WinError 10061)

echo ============================================================
echo  GazelCRM: устранение остаточного прокси от VPN
echo  (WinError 10061: запросы идут на 127.0.0.1, прокси мёртв)
echo ============================================================
echo.
echo --- Текущие настройки WinHTTP:
netsh winhttp show proxy

echo.
echo --- Пользовательский прокси (реестр):
reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v ProxyEnable 2>nul
reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v ProxyServer 2>nul
reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v AutoConfigURL 2>nul

echo.
echo --- Переменные окружения текущей сессии:
set | findstr /i "proxy"

echo.
echo --- Переменные окружения пользователя (реестр):
reg query "HKCU\Environment" 2>nul | findstr /i "proxy"

echo.
echo ============================================================
echo  Отключаю прокси...
echo ============================================================
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v ProxyEnable /t REG_DWORD /d 0 /f
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v ProxyServer /f 2>nul
reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings" /v AutoConfigURL /f 2>nul
netsh winhttp reset proxy
reg delete "HKCU\Environment" /v HTTP_PROXY /f 2>nul
reg delete "HKCU\Environment" /v HTTPS_PROXY /f 2>nul
set HTTP_PROXY=
set HTTPS_PROXY=
set http_proxy=
set https_proxy=

echo.
echo [ГОТОВО] Прокси отключены.
echo.
echo Теперь: 1) закрой CRM, если открыта; 2) запусти dev_start.bat —
echo он должен подтянуть обновления с Яндекс Диска без предупреждений.
echo.
echo Если VPN нужен для работы — включай его, но в настройках VPN
echo выбери режим без системного прокси.
pause
