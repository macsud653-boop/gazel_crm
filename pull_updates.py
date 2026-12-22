# -*- coding: utf-8 -*-
"""Автообновление кода GazelCRM с Яндекс Диска.

Тянет только код и шаблоны. База (gazel.db*), конфиги с токенами и личные
файлы (печати) не трогаются. Запускается автоматически из dev_start.bat;
ошибки сети не мешают запуску CRM — она стартует с локальной копией.
"""
import hashlib
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "sync_config.json"
API = "https://cloud-api.yandex.net/v1/disk/resources"
REMOTE_ROOT = "/gazel_crm"
REMOTE_ROOT_ALT = "disk:/gazel_crm"

ALLOWED_ROOT_FILES = {
    "desktop.py",
    "requirements.txt",
    "build.bat",
    "release.bat",
    "dev_start.bat",
    "build_release_v156.py",
  "enable_autostart.bat",
  "setup_gh.bat",
  "print_service.py",
  "enable_print_autostart.bat",
}
SKIP_DIRS = {
    "venv", "dist", "build", ".git", "installer", "__pycache__",
    "_backups", "src", "output", "stamps",
}
MAX_FILES = 400


def load_token():
    if not CONFIG_PATH.exists():
        return None
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return None
    token = str(cfg.get("token") or "").strip()
    return token or None


def api_get(url, token):
    req = urllib.request.Request(
        url, headers={"Authorization": f"OAuth {token}", "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def list_dir(token, remote_path):
    q = urllib.parse.quote(remote_path)
    url = (f"{API}?limit=1000"
           f"&fields=_embedded.items.name,_embedded.items.type,"
           f"_embedded.items.path,_embedded.items.md5"
           f"&path={q}")
    data = api_get(url, token)
    return (data.get("_embedded") or {}).get("items") or []


def local_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def download_file(token, remote_path, local_path):
    q = urllib.parse.quote(remote_path)
    data = api_get(f"{API}/download?path={q}", token)
    href = data["href"]
    with urllib.request.urlopen(href, timeout=180) as resp, open(local_path, "wb") as out:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            out.write(chunk)


def _skip_dir(name):
    return name in SKIP_DIRS or name.endswith("_backup_old")


def _allow_file(parts, name):
    # parts[0] == "" означает файл в корне проекта
    if parts[0] == "":
        return name in ALLOWED_ROOT_FILES
    if parts[0] == "app":
        if len(parts) == 1:
            return name.endswith(".py")
        if parts[1] == "templates":
            return name.endswith(".html")
        if parts[1] == "static":
            return True
        return name.endswith(".py")
    if parts[0] == ".github":
        return True
    return False


def _error_body(e):
    try:
        data = json.loads(e.read().decode("utf-8", "ignore"))
        return data.get("message") or data.get("description") or ""
    except Exception:
        return ""


def collect_remote(token, path=REMOTE_ROOT, rel=""):
    """Рекурсивный список файлов с Диска: [(относительный путь, md5)] или None при ошибке."""
    files = []
    try:
        items = list_dir(token, path)
    except urllib.error.HTTPError as e:
        if e.code == 404 and not rel:
            # Пробуем альтернативный формат пути — так же обращается sync_ydisk.py
            try:
                items = list_dir(token, REMOTE_ROOT_ALT)
                path = REMOTE_ROOT_ALT
            except urllib.error.HTTPError as e2:
                print(f"[ОШИБКА] Яндекс Диск ответил 404 для {REMOTE_ROOT} и {REMOTE_ROOT_ALT}: {_error_body(e2)}")
                print("[ПОДСКАЗКА] Скорее всего токен в sync_config.json принадлежит другому аккаунту Яндекса или ограничен. Проверь: CRM → Настройки → Синхронизация базы — укажи токен того аккаунта, где лежит папка gazel_crm.")
                return None
            except Exception as e2:
                print(f"[ПРЕДУПРЕЖДЕНИЕ] Нет связи с Яндекс Диском ({e2}) — запускаю локальную копию.")
                return None
        else:
            raise
    for item in items:
        name = item.get("name") or ""
        if item.get("type") == "dir":
            if _skip_dir(name):
                continue
            files.extend(collect_remote(token, f"{path}/{name}", name if not rel else f"{rel}/{name}"))
        else:
            child_rel = name if not rel else f"{rel}/{name}"
            # parts[0] == "" означает файл в корне проекта
            parts = [""] if not rel else child_rel.split("/")
            if _allow_file(parts, name):
                files.append((child_rel, item.get("md5") or ""))
    return files


def main():
    token = load_token()
    if not token:
        print("[ИНФО] В sync_config.json нет токена — обновления кода пропущены, запускаю локальную копию.")
        return 0
    try:
        remote_files = collect_remote(token)
    except urllib.error.HTTPError as e:
        print(f"[ПРЕДУПРЕЖДЕНИЕ] Яндекс Диск ответил {e.code}: {_error_body(e) or 'без деталей'}")
        if e.code == 401:
            print("[ИНФО] Токен устарел или недействителен — обнови его в CRM (Настройки → Синхронизация базы), потом перезапусти dev_start.bat.")
        print("[ИНФО] Запускаю локальную копию.")
        return 0
    except Exception as e:
        print(f"[ПРЕДУПРЕЖДЕНИЕ] Нет связи с Яндекс Диском ({e}) — запускаю локальную копию.")
        return 0
    if remote_files is None:
        return 0
    if not remote_files:
        print("[ПРЕДУПРЕЖДЕНИЕ] Диск вернул пустой список файлов — обновление пропущено, запускаю локальную копию.")
        return 0
    if len(remote_files) > MAX_FILES:
        print(f"[ПРЕДУПРЕЖДЕНИЕ] Слишком много файлов ({len(remote_files)}) — обновление пропущено.")
        return 0

    updated = []
    for rel, remote_md5 in remote_files:
        # dev_start.bat сейчас выполняется — новый вариант кладём рядом, применится при следующем запуске
        target = ROOT / "dev_start.bat.new" if rel == "dev_start.bat" else ROOT / rel
        local = ROOT / rel
        if target.exists() and local.exists() and local_md5(local) == remote_md5:
            continue
        try:
            download_file(token, f"{REMOTE_ROOT}/{rel}", str(target))
            updated.append(rel)
        except Exception as e:
            print(f"[ПРЕДУПРЕЖДЕНИЕ] Не скачался {rel}: {e}")

    if updated:
        print(f"[ОК] Обновлено файлов: {len(updated)}")
        for rel in updated:
            print(f"  • {rel}")
        if "dev_start.bat" in updated:
            print("[ИНФО] Обновился запускщик dev_start.bat — перезапусти его.")
    else:
        print("[ОК] Все файлы актуальны.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
