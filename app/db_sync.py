# -*- coding: utf-8 -*-
"""Автоматическая синхронизация базы GazelCRM с Яндекс Диском.

- при запуске: если локальной gazel.db ещё нет — восстанавливается последняя
  копия с Диска (папка из настроек, по умолчанию /GazelCRM);
- в фоне (каждые 15 минут) и при закрытии окна — база выгружается на Диск;
- никогда не затирает на Диске базу более свежую, чем локальная, и не выгружает
  пустую базу поверх существующей на Диске;
- использует тот же токен и папку, что и ручная синхронизация в настройках CRM;
- ошибки сети не прерывают работу CRM. Только стандартная библиотека.
"""
import hashlib
import json
import platform
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path


def _app_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


APP_ROOT = _app_root()
DB_PATH = APP_ROOT / "gazel.db"
CONFIG_PATH = APP_ROOT / "integrations_config.json"
LEGACY_CONFIG = APP_ROOT / "sync_config.json"
LOG_PATH = APP_ROOT / "db_sync_log.txt"

INTERVAL_SEC = 15 * 60
_started = False
_lock = threading.Lock()
_timer_lock = threading.Lock()
_push_timer = None
_device_cache = None


def _device_id() -> str:
    """Маркер устройства: device_name из integrations_config.json (если задан) или имя компьютера."""
    global _device_cache
    if _device_cache:
        return _device_cache
    try:
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            name = str((cfg or {}).get("device_name") or "").strip()
            if name:
                _device_cache = name
                return name
    except Exception:
        pass
    try:
        _device_cache = platform.node() or "PC"
    except Exception:
        _device_cache = "PC"
    return _device_cache


def _device_mode() -> str:
    """dev — запуск из папки проекта, installed — из установленной CRM."""
    return "installed" if getattr(sys, "frozen", False) else "dev"


def _mark_device_in_copy(db_copy: Path, action: str):
    """Записать в копию базы, какое устройство и когда её выгружает (таблица device_info, строка id=1)."""
    try:
        con = sqlite3.connect(str(db_copy))
        try:
            con.execute(
                "CREATE TABLE IF NOT EXISTS device_info ("
                "id INTEGER PRIMARY KEY CHECK (id=1), device_id TEXT, device_mode TEXT, last_sync TEXT, last_action TEXT)"
            )
            con.execute("DELETE FROM device_info WHERE id <> 1")
            con.execute(
                "INSERT OR REPLACE INTO device_info (id, device_id, device_mode, last_sync, last_action) "
                "VALUES (1, ?, ?, ?, ?)",
                (_device_id(), _device_mode(), datetime.now().strftime("%Y-%m-%d %H:%M:%S"), action),
            )
            con.commit()
        finally:
            con.close()
    except Exception as e:
        _log(f"[device] Не удалось записать маркер устройства: {e}")


def _append_sync_log(action: str, md5_hex: str = "", size: int = 0, note: str = ""):
    """Журнал синхронизации на Диске (/<root>/sync_log.json): кто, когда и что выгружал/скачивал."""
    try:
        token, root_dir = _load_token()
        if not token:
            return
        entries = []
        try:
            raw_log = _download_bytes(token, f"{root_dir}/sync_log.json")
            data = json.loads(raw_log.decode("utf-8", errors="ignore"))
            if isinstance(data, list):
                entries = data
        except Exception:
            entries = []
        entries.insert(0, {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "device": _device_id(),
            "mode": _device_mode(),
            "action": action,
            "md5": md5_hex,
            "size": size,
            "note": note,
        })
        _upload_bytes(token, f"{root_dir}/sync_log.json",
                      json.dumps(entries[:100], ensure_ascii=False, indent=1).encode("utf-8"))
    except Exception as e:
        _log(f"[synclog] Не удалось обновить журнал на Диске: {e}")


def _log(text: str):
    try:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        lines = f"[{stamp}] {text}\n"
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 60 * 1024:
                keep = LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()[-200:]
                LOG_PATH.write_text("\n".join(keep) + "\n", encoding="utf-8")
        except Exception:
            pass
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(lines)
    except Exception:
        pass


def _load_token():
    """Токен и папка Диска: integrations_config.json, fallback на sync_config.json."""
    try:
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            tok = str((cfg or {}).get("ydisk_token") or "").strip()
            if tok:
                return tok, str((cfg or {}).get("ydisk_root_folder") or "GazelCRM").strip("/")
    except Exception:
        pass
    try:
        if LEGACY_CONFIG.exists():
            cfg = json.loads(LEGACY_CONFIG.read_text(encoding="utf-8"))
            tok = str((cfg or {}).get("token") or "").strip()
            if tok:
                return tok, "GazelCRM"
    except Exception:
        pass
    return None, "GazelCRM"


def _headers(token: str):
    return {"Authorization": f"OAuth {token}", "Accept": "application/json"}


def _ensure_folder(token: str, folder_path: str):
    parts = [p for p in folder_path.strip("/").split("/") if p]
    current = ""
    for p in parts:
        current = f"{current}/{p}"
        url = "https://cloud-api.yandex.net/v1/disk/resources?" + urllib.parse.urlencode({"path": f"disk:{current}"})
        req = urllib.request.Request(url, method="PUT", headers=_headers(token))
        try:
            with urllib.request.urlopen(req, timeout=15):
                pass
        except urllib.error.HTTPError as e:
            if e.code != 409:
                raise


def _upload_bytes(token: str, remote_path: str, content: bytes):
    url = "https://cloud-api.yandex.net/v1/disk/resources/upload?" + urllib.parse.urlencode({
        "path": f"disk:/{remote_path.lstrip('/')}",
        "overwrite": "true",
    })
    req = urllib.request.Request(url, method="GET", headers=_headers(token))
    with urllib.request.urlopen(req, timeout=20) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    href = info.get("href")
    if not href:
        raise RuntimeError("Диск не выдал ссылку для загрузки")
    put_req = urllib.request.Request(href, data=content, method="PUT")
    with urllib.request.urlopen(put_req, timeout=120):
        pass


def _download_bytes(token: str, remote_path: str) -> bytes:
    url = "https://cloud-api.yandex.net/v1/disk/resources/download?" + urllib.parse.urlencode({
        "path": f"disk:/{remote_path.lstrip('/')}",
    })
    req = urllib.request.Request(url, method="GET", headers=_headers(token))
    with urllib.request.urlopen(req, timeout=20) as resp:
        info = json.loads(resp.read().decode("utf-8"))
    href = info.get("href")
    if not href:
        raise RuntimeError("Диск не вернул ссылку для скачивания")
    with urllib.request.urlopen(href, timeout=120) as f_resp:
        return f_resp.read()


def _remote_modified(token: str, root_dir: str):
    """Время изменения /{root_dir}/gazel.db на Диске (ISO-строка) или None, если файла нет."""
    url = "https://cloud-api.yandex.net/v1/disk/resources?" + urllib.parse.urlencode({
        "path": f"disk:/{root_dir}/gazel.db",
        "fields": "modified",
    })
    req = urllib.request.Request(url, method="GET", headers=_headers(token))
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            info = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    return info.get("modified")


def _is_empty_db() -> bool:
    try:
        con = sqlite3.connect(str(DB_PATH))
        try:
            cur = con.execute("SELECT COUNT(*) FROM orders")
            return (cur.fetchone() or [1])[0] == 0
        finally:
            con.close()
    except Exception:
        return False


def _make_safe_copy(dst: Path):
    """Согласованная копия базы через SQLite backup API — безопасно даже при работающей CRM."""
    src = sqlite3.connect(str(DB_PATH))
    out = sqlite3.connect(str(dst))
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()


def restore_if_missing():
    """Восстановить базу с Диска, если локальной ещё нет. Возвращает текст для лога или None."""
    if DB_PATH.exists() and DB_PATH.stat().st_size > 0:
        return None
    token, root_dir = _load_token()
    if not token:
        _log("[restore] Токен не задан — восстановление пропущено.")
        return None
    try:
        raw = _download_bytes(token, f"{root_dir}/gazel.db")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            _log("[restore] На Диске пока нет резервной базы — начинаю с пустой.")
            return None
        _log(f"[restore] Диск ответил HTTP {e.code} — восстановление пропущено.")
        return None
    except Exception as e:
        _log(f"[restore] Нет связи с Диском ({e}) — восстановление пропущено.")
        return None
    if not raw or len(raw) < 100 or not raw.startswith(b"SQLite format 3"):
        _log("[restore] Файл на Диске не похож на базу SQLite — восстановление пропущено.")
        return None
    tmp = APP_ROOT / "gazel_restore.tmp"
    tmp.write_bytes(raw)
    tmp.replace(DB_PATH)
    ts = datetime.now().strftime("%d.%m.%Y %H:%M")
    _log(f"[restore] База восстановлена с Яндекс Диска ({ts}), {len(raw)} байт.")
    try:
        _append_sync_log("restore", hashlib.md5(raw).hexdigest(), len(raw), note="автовосстановление при запуске")
    except Exception:
        pass
    return f"База восстановлена с Яндекс Диска ({ts})."


def _update_last_sync(ts: str, reason: str):
    prefix = "Выгрузка" if reason == "manual" else ("Финальная выгрузка" if reason == "exit" else "Авто-выгрузка")
    try:
        cfg = {}
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                cfg["ydisk_last_sync"] = f"{prefix} {ts}"
                CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    try:
        old = {}
        if LEGACY_CONFIG.exists():
            old = json.loads(LEGACY_CONFIG.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                old["last_sync"] = f"{prefix} {ts}"
                LEGACY_CONFIG.write_text(json.dumps(old, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def push_to_disk(reason: str = "manual", keep_snapshot: bool = False):
    """Выгрузить базу на Диск. С предохранителями: не затирает более свежую дисковую базу,
    не выгружает пустую базу поверх существующей на Диске."""
    with _lock:
        token, root_dir = _load_token()
        if not token:
            return {"ok": False, "error": "Не указан OAuth-токен Яндекс Диска."}
        if not DB_PATH.exists() or DB_PATH.stat().st_size == 0:
            return {"ok": False, "error": "Файл базы gazel.db не найден."}
        if _is_empty_db():
            _log(f"[{reason}] Локальная база пуста — выгрузка пропущена (чтобы не затереть резервную).")
            return {"ok": False, "error": "База пуста — выгрузка пропущена."}
        try:
            remote_ts = _remote_modified(token, root_dir)
        except Exception as e:
            _log(f"[{reason}] Не удалось проверить Диск: {e}")
            return {"ok": False, "error": str(e)}
        if remote_ts:
            try:
                remote_epoch = datetime.fromisoformat(remote_ts.replace("Z", "+00:00")).timestamp()
                if remote_epoch > DB_PATH.stat().st_mtime + 2:
                    _log(f"[{reason}] На Диске база новее локальной — не перезаписываю.")
                    return {"ok": False, "error": "На Диске более свежая база — выгрузка отменена."}
            except Exception:
                pass
        raw = b""
        tmp = APP_ROOT / "gazel_sync.tmp"
        try:
            _make_safe_copy(tmp)
            _mark_device_in_copy(tmp, reason)
            raw = tmp.read_bytes()
            _ensure_folder(token, root_dir)
            _upload_bytes(token, f"{root_dir}/gazel.db", raw)
            if keep_snapshot:
                _ensure_folder(token, f"{root_dir}/Snapshots")
                snap = f"gazel_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.db"
                _upload_bytes(token, f"{root_dir}/Snapshots/{snap}", raw)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
        ts = datetime.now().strftime("%d.%m.%Y %H:%M")
        _log(f"[{reason}] База выгружена на Диск ({ts}), {len(raw)} байт.")
        _update_last_sync(ts, reason)
        try:
            _append_sync_log("push", hashlib.md5(raw).hexdigest(), len(raw), note=reason)
        except Exception:
            pass
        return {"ok": True, "message": f"База выгружена на Яндекс Диск ({ts})."}


def _dirty_push():
    try:
        push_to_disk("on-save", keep_snapshot=False)
    except Exception as e:
        _log(f"[on-save] Ошибка: {e}")


def schedule_push(delay: int = 60):
    """Отложенная выгрузка с накоплением: серия изменений = одна выгрузка на Диск."""
    global _push_timer
    with _timer_lock:
        if _push_timer is not None:
            _push_timer.cancel()
        _push_timer = threading.Timer(delay, _dirty_push)
        _push_timer.daemon = True
        _push_timer.start()


def _on_session_commit(session):
    try:
        schedule_push()
    except Exception:
        pass


def install_commit_hook():
    """Хук SQLAlchemy: после каждого коммита (сохранение заказ-наряда, операция в ДДС,
    правка склада и т.д.) планируется отложенная выгрузка базы на Диск."""
    try:
        from sqlalchemy import event
        from sqlalchemy.orm import Session
        event.listen(Session, "after_commit", _on_session_commit)
        _log("[hook] Выгрузка после изменений базы включена (задержка 60 сек).")
    except Exception as e:
        _log(f"[hook] Не удалось установить хук: {e}")


def _background_loop():
    while True:
        time.sleep(INTERVAL_SEC)
        try:
            push_to_disk("background", keep_snapshot=False)
        except Exception as e:
            _log(f"[background] Ошибка: {e}")


def start_background_sync():
    global _started
    if _started:
        return
    _started = True
    t = threading.Thread(target=_background_loop, daemon=True)
    t.start()
    _log("[start] Автосинхронизация базы включена: выгрузка каждые 15 минут.")


def shutdown_push():
    """Финальная выгрузка базы при закрытии CRM (с снапшотом в Snapshots)."""
    try:
        res = push_to_disk("exit", keep_snapshot=True)
        if res.get("ok"):
            _log("[exit] Финальная выгрузка при закрытии выполнена.")
    except Exception as e:
        _log(f"[exit] Ошибка финальной выгрузки: {e}")
