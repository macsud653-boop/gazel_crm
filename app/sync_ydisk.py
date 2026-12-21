import hashlib
import json
import shutil
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

CONFIG_PATH = Path("sync_config.json")
DB_PATH = Path("gazel.db")
REMOTE_DIR = "/GazelCRM"
REMOTE_FILE = "/GazelCRM/gazel.db"


def load_config() -> dict:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"token": "", "last_sync": ""}


def save_config(token: str, last_sync: str = None):
    cfg = load_config()
    if token is not None:
        cfg["token"] = token.strip()
    if last_sync is not None:
        cfg["last_sync"] = last_sync
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def _api_request(url: str, token: str, method: str = "GET", data: bytes = None):
    req = urllib.request.Request(url, data=data, method=method)
    if token:
        req.add_header("Authorization", f"OAuth {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read()
            return resp.status, body
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except Exception as e:
        raise RuntimeError(f"Нет связи с Яндекс Диском: {e}")


def push_to_ydisk() -> str:
    cfg = load_config()
    token = cfg.get("token", "").strip()
    if not token:
        raise RuntimeError("Сначала укажите OAuth-токен Яндекс Диска.")
    if not DB_PATH.exists():
        raise RuntimeError("Локальная база gazel.db не найдена.")

    # 1. Создаём папку /GazelCRM (если уже есть — вернёт 409, это нормально)
    dir_q = urllib.parse.quote(REMOTE_DIR)
    status, _ = _api_request(f"https://cloud-api.yandex.net/v1/disk/resources?path={dir_q}", token, method="PUT")
    if status not in (201, 409):
        raise RuntimeError(f"Ошибка доступа к Яндекс Диску (код {status}). Проверьте токен.")

    # 2. Получаем ссылку для загрузки
    file_q = urllib.parse.quote(REMOTE_FILE)
    status, body = _api_request(
        f"https://cloud-api.yandex.net/v1/disk/resources/upload?path={file_q}&overwrite=true",
        token,
        method="GET",
    )
    if status != 200:
        raise RuntimeError(f"Не удалось получить ссылку загрузки (код {status}).")
    href = json.loads(body.decode("utf-8"))["href"]

    # 3. Делаем безопасную копию SQLite перед отправкой
    tmp_path = Path("gazel_upload.tmp")
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(tmp_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    # Маркер устройства в копию базы (кто выгружал)
    try:
        from app.db_sync import _mark_device_in_copy
        _mark_device_in_copy(tmp_path, "manual push")
    except Exception:
        pass

    try:
        file_bytes = tmp_path.read_bytes()
        status, _ = _api_request(href, token="", method="PUT", data=file_bytes)
        if status not in (200, 201, 202):
            raise RuntimeError(f"Ошибка при отправке файла (код {status}).")
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    try:
        from app.db_sync import _append_sync_log
        _append_sync_log("push", hashlib.md5(file_bytes).hexdigest(), len(file_bytes), note="ручная выгрузка (настройки)")
    except Exception:
        pass
    now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
    save_config(token, last_sync=f"Выгружено {now_str}")
    return f"База успешно выгружена на Яндекс Диск ({now_str})."


def pull_from_ydisk() -> str:
    cfg = load_config()
    token = cfg.get("token", "").strip()
    if not token:
        raise RuntimeError("Сначала укажите OAuth-токен Яндекс Диска.")

    # 1. Получаем ссылку для скачивания
    file_q = urllib.parse.quote(REMOTE_FILE)
    status, body = _api_request(
        f"https://cloud-api.yandex.net/v1/disk/resources/download?path={file_q}",
        token,
        method="GET",
    )
    if status == 404:
        raise RuntimeError("На Яндекс Диске ещё нет файла /GazelCRM/gazel.db. Сначала выгрузите базу с компьютера администратора.")
    if status != 200:
        raise RuntimeError(f"Ошибка Яндекс Диска (код {status}). Проверьте токен.")

    href = json.loads(body.decode("utf-8"))["href"]

    # 2. Скачиваем во временный файл
    tmp_path = Path("gazel_download.tmp")
    status, file_bytes = _api_request(href, token="", method="GET")
    if status != 200 or len(file_bytes) < 100:
        raise RuntimeError(f"Не удалось скачать файл базы (код {status}).")
    tmp_path.write_bytes(file_bytes)

    # 3. Закрываем соединения SQLAlchemy и подменяем базу (сохраняя резервную копию)
    from app.database import engine
    engine.dispose()

    if DB_PATH.exists():
        shutil.copy2(DB_PATH, Path("gazel.db.bak"))
    shutil.move(str(tmp_path), str(DB_PATH))

    # После подмены базы заново создаём отсутствующие таблицы текущих моделей,
    # чтобы восстановленная копия не роняла новые функции (service_works и т.д.)
    try:
        from app.database import Base
        Base.metadata.create_all(bind=engine)
    except Exception:
        pass

    try:
        from app.db_sync import _append_sync_log
        _append_sync_log("pull", hashlib.md5(file_bytes).hexdigest(), len(file_bytes), note="ручное скачивание с Диска")
    except Exception:
        pass
    now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
    save_config(token, last_sync=f"Скачано {now_str}")
    return f"Свежая база успешно загружена с Яндекс Диска ({now_str})."
