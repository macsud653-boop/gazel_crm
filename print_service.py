# -*- coding: utf-8 -*-
"""
GazelCRM - печатная служба (print_service.py)

Следит за папкой /gazel_crm/print_queue/ на Яндекс Диске:
  новый файл (PDF) -> скачивает во временную -> печатает через SumatraPDF
  -> перемещает на Диск в /gazel_crm/print_done/.
Неудачные попытки после 3 раз -> /gazel_crm/print_failed/.

Требования:
  - sync_config.json рядом со скриптом (там же, где dev_start.bat) - токен Диска.
  - tools/sumatrapdf.exe (лежит на Диске, скрипт сам скачает при первом запуске).
  - Windows, принтер с установленным драйвером (Pantum BM2302W).

Запуск:  venv\Scripts\python.exe print_service.py
Останов: Ctrl+C в окне консоли.

Опционально: имя принтера можно задать в sync_config.json полем "printer".
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

try:
    import requests
    import urllib3
    urllib3.disable_warnings()
except ImportError:
    print("[ОШИБКА] Нужен пакет requests: venv\\Scripts\\python.exe -m pip install requests")
    sys.exit(1)

API = "https://cloud-api.yandex.net/v1/disk/resources"
ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "sync_config.json"
TOOLS_DIR = ROOT / "tools"
SUMATRA = TOOLS_DIR / "sumatrapdf.exe"
TMP_DIR = ROOT / "_print_tmp"
QUEUE_REMOTE = "/gazel_crm/print_queue"
DONE_REMOTE = "/gazel_crm/print_done"
FAILED_REMOTE = "/gazel_crm/print_failed"
LOG = ROOT / "print_service_log.txt"
POLL_SEC = 20
MAX_TRIES = 3
ALLOWED_EXT = {".pdf"}

_tries = {}
_sent = set()


def log(msg):
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        lines = LOG.read_text(encoding="utf-8", errors="replace").splitlines() if LOG.exists() else []
        lines.append(line)
        LOG.write_text("\n".join(lines[-200:]), encoding="utf-8")
    except Exception:
        pass


def load_config():
    try:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
        return cfg.get("token", ""), cfg.get("printer", "")
    except Exception as e:
        log("ОШИБКА чтения %s: %s" % (CONFIG.name, e))
        sys.exit(1)


def api_session(token):
    s = requests.Session()
    s.verify = False
    s.headers.update({"Authorization": "OAuth " + token})
    return s


def ensure_remote_dirs(s):
    for p in (QUEUE_REMOTE, DONE_REMOTE, FAILED_REMOTE):
        try:
            s.put(API, params={"path": p})
        except Exception:
            pass


def list_queue(s):
    try:
        r = s.get(API, params={"path": QUEUE_REMOTE, "limit": 100})
        if r.status_code == 200:
            items = r.json().get("_embedded", {}).get("items", [])
            return [i["name"] for i in items if i.get("type") == "file"
                    and Path(i["name"]).suffix.lower() in ALLOWED_EXT]
        if r.status_code == 404:
            ensure_remote_dirs(s)
            return []
        log("Список очереди: HTTP %s" % r.status_code)
    except Exception as e:
        log("Список очереди: %s" % e)
    return []


def download_file(s, name):
    try:
        r = s.get(API, params={"path": "%s/%s" % (QUEUE_REMOTE, name)})
        if r.status_code != 200:
            log("Ссылка на %s: HTTP %s" % (name, r.status_code))
            return None
        href = r.json().get("file") or r.json().get("href")
        d = s.get(href)
        if d.status_code != 200:
            log("Скачивание %s: HTTP %s" % (name, d.status_code))
            return None
        TMP_DIR.mkdir(exist_ok=True)
        local = TMP_DIR / name
        local.write_bytes(d.content)
        return local
    except Exception as e:
        log("Скачивание %s: %s" % (name, e))
        return None


def ensure_sumatra(s):
    if SUMATRA.exists() and SUMATRA.stat().st_size > 1000000:
        return True
    TOOLS_DIR.mkdir(exist_ok=True)
    try:
        r = s.get(API, params={"path": "/gazel_crm/tools/sumatrapdf.exe"})
        if r.status_code != 200:
            log("sumatrapdf.exe на Диске не найден (HTTP %s)" % r.status_code)
            return False
        d = s.get(r.json()["file"])
        if d.status_code != 200:
            log("Скачивание sumatrapdf.exe: HTTP %s" % d.status_code)
            return False
        SUMATRA.write_bytes(d.content)
        log("sumatrapdf.exe скачан (%s байт)" % len(d.content))
        return True
    except Exception as e:
        log("Скачивание sumatrapdf.exe: %s" % e)
        return False


def move_remote(s, from_path, to_path):
    try:
        r = s.post(API + "/move", params={"from": from_path, "overwrite": "false"})
        return r.status_code in (200, 201, 409)
    except Exception as e:
        log("Перемещение %s: %s" % (from_path, e))
        return False


def print_file(local_path, printer):
    """Печать через SumatraPDF. Возвращает True при успехе (exit code 0)."""
    args = [str(SUMATRA), "-print-to", printer, "-print-settings", "noscale",
            "-exit-when-done", str(local_path)]
    try:
        proc = subprocess.run(args, capture_output=True, timeout=120,
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        if proc.returncode == 0:
            return True
        log("Sumatra вернул код %s: %s" % (proc.returncode, proc.stderr.decode("utf-8", "ignore")[:200]))
        return False
    except FileNotFoundError:
        log("sumatrapdf.exe не найден - fallback через ассоциированное приложение")
        try:
            os.startfile(str(local_path), "print")
            return True
        except Exception as e:
            log("Fallback печать: %s" % e)
            return False
    except Exception as e:
        log("Печать: %s" % e)
        return False


def cleanup_tmp(name):
    try:
        (TMP_DIR / name).unlink(missing_ok=True)
    except Exception:
        pass



def detect_printer(printer_from_cfg):
    """Имя принтера из конфига или автопоиск Pantum через PowerShell."""
    if printer_from_cfg:
        return printer_from_cfg
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "(Get-Printer | Where-Object { $_.Name -match 'pantum' } | "
             "Select-Object -First 1).Name"],
            capture_output=True, text=True, timeout=20)
        name = (out.stdout or "").strip()
        if name:
            log("Найден принтер: %s" % name)
            return name
        log("Принтер Pantum не найден - печать на принтер по умолчанию")
    except Exception as e:
        log("Поиск принтера: %s" % e)
    return ""


def printer_offline(printer_name):
    """True, если принтер в автономном/выключенном/спящем состоянии.
    Проверяем WorkOffline, PrinterStatus (7 = Offline) и
    DetectedErrorState (9 = Offline) через WMI."""
    if not printer_name:
        return False
    safe = printer_name.replace("'", "''")
    cmd = (
        "$p = Get-CimInstance Win32_Printer | Where-Object { $_.Name -eq '%s' }; "
        "if ($p -eq $null) { 'unknown' } "
        "elseif ($p.WorkOffline -or $p.PrinterStatus -eq 7 -or $p.DetectedErrorState -eq 9) { 'true' } "
        "else { 'false' }" % safe
    )
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                             capture_output=True, text=True, timeout=20)
        answer = (out.stdout or "").strip().lower()
        if answer == "unknown":
            # принтер пропал из системы (сон USB) — считаем офлайн
            return True
        return answer == "true"
    except Exception:
        return False


def main():
    token, printer = load_config()
    if not token:
        log("В sync_config.json нет токена Диска")
        sys.exit(1)
    printer = detect_printer(printer)
    s = api_session(token)
    ensure_remote_dirs(s)
    if not ensure_sumatra(s):
        log("Нет sumatrapdf.exe - печать невозможна, выхожу")
        sys.exit(1)
    log("Служба печати запущена. Очередь: %s. Принтер: %s" % (QUEUE_REMOTE, printer or "по умолчанию"))

    while True:
        _sent.clear()
        for name in list_queue(s):
            if name in _sent:
                continue
            _sent.add(name)
            tries = _tries.get(name, 0)
            if tries >= MAX_TRIES:
                if move_remote(s, "%s/%s" % (QUEUE_REMOTE, name), "%s/%s" % (FAILED_REMOTE, name)):
                    log("%s: превышено число попыток -> print_failed/" % name)
                    _tries.pop(name, None)
                continue
            if printer_offline(printer):
                log("%s: принтер офлайн - задание подождёт в очереди Windows" % name)
                continue
            local = download_file(s, name)
            if not local:
                _tries[name] = tries + 1
                continue
            ok = print_file(local, printer)
            if ok:
                if move_remote(s, "%s/%s" % (QUEUE_REMOTE, name), "%s/%s" % (DONE_REMOTE, name)):
                    log("%s: напечатано -> print_done/" % name)
                    _tries.pop(name, None)
                cleanup_tmp(name)
            else:
                _tries[name] = tries + 1
                log("%s: печать не удалась (попытка %s/%s)" % (name, _tries[name], MAX_TRIES))
                cleanup_tmp(name)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Служба печати остановлена пользователем")
