from pathlib import Path
import multiprocessing
import os
import sys
import socket
import threading
import time
import uvicorn
import webview

if getattr(sys, "frozen", False):
    os.chdir(os.path.dirname(sys.executable))

# Автовосстановление базы с Яндекс Диска — до инициализации приложения
try:
    from app.db_sync import restore_if_missing, install_commit_hook, start_background_sync, shutdown_push
except Exception as _sync_import_err:
    restore_if_missing = None
    print(f"[БАЗА] Модуль синхронизации недоступен: {_sync_import_err}")

if restore_if_missing is not None:
    try:
        _restored = restore_if_missing()
        if _restored:
            print(_restored)
    except Exception as _restore_err:
        print(f"[БАЗА] Восстановление не выполнено: {_restore_err}")

from app.main import app


class WindowApi:
    def __init__(self):
        self._window = None

    def set_window(self, window):
        self._window = window

    def minimize(self):
        if self._window:
            self._window.minimize()

    def toggle_fullscreen(self):
        if self._window:
            self._window.toggle_fullscreen()

    def close(self):
        if self._window:
            self._window.destroy()


def start_server():
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")


def wait_for_server(host="127.0.0.1", port=8000, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


if __name__ == "__main__":
    multiprocessing.freeze_support()
    server_thread = threading.Thread(target=start_server, daemon=True)
    server_thread.start()
    wait_for_server()

    if restore_if_missing is not None:
        try:
            install_commit_hook()
        except Exception:
            pass
        try:
            start_background_sync()
        except Exception:
            pass

    try:
        from app.updater import start_auto_check
        start_auto_check()
        print("[updater] Фоновая проверка обновлений запущена (сразу + каждые 6 ч)")
    except Exception as _upd_err:
        print(f"[updater] Авто-проверка обновлений недоступна: {_upd_err}")

    api = WindowApi()
    window = webview.create_window(
        title="ГазельСервисСпб — CRM",
        url="http://127.0.0.1:8000",
        width=1280,
        height=820,
        min_size=(960, 640),
        fullscreen=True,
        background_color="#060a10",
        js_api=api,
    )
    api.set_window(window)
    webview.start(private_mode=False, storage_path=str(Path.home() / '.gazel_crm_webview'))

    # После закрытия окна — финальная выгрузка базы на Яндекс Диск
    if restore_if_missing is not None:
        try:
            shutdown_push()
        except Exception:
            pass
