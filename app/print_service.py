# -*- coding: utf-8 -*-
"""
Печать документов на принтер компьютера, где запущена CRM (в сервисе).

Нужно для удалённой работы: пользователь из дома отправляет документ,
а печатается он на принтере, подключённом к компьютеру сервиса.

Порядок попыток печати PDF:
1. SumatraPDF.exe в папке tools/ рядом с CRM (портативная версия).
2. Если нет - CRM скачивает SumatraPDF с официальных источников.
3. Резервный путь: системная команда "Печать" для PDF-файлов (os.startfile).

Имя принтера берётся из integrations_config.json (ключ print_printer_name).
Если ключ не задан - печатает на принтер по умолчанию Windows.
"""

import json
import os
import re
import subprocess
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
TOOLS_DIR = BASE_DIR / "tools"
CONFIG_PATH = BASE_DIR / "integrations_config.json"

SUMATRA_URLS = [
    "https://github.com/sumatrapdfreader/sumatrapdf/releases/download/3.5.2rel/SumatraPDF-3.5.2-64.zip",
    "https://github.com/sumatrapdfreader/sumatrapdf/releases/download/3.6.1rel/SumatraPDF-3.6.1-64.zip",
    "https://kjkpub.s3.amazonaws.com/sumatrapdf/rel/SumatraPDF-3.5.2-64.zip",
]
SUMATRA_API_URL = "https://api.github.com/repos/sumatrapdfreader/sumatrapdf/releases/latest"


def _sumatra_path() -> Optional[Path]:
    for cand in (TOOLS_DIR / "SumatraPDF.exe", BASE_DIR / "SumatraPDF.exe"):
        if cand.exists():
            return cand
    return None


def _download_sumatra() -> Optional[Path]:
    """Скачивает портативную SumatraPDF и кладёт SumatraPDF.exe в tools/."""
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = TOOLS_DIR / "sumatra_portable.zip"
    urls = [u for u in SUMATRA_URLS if u.strip()]
    try:
        req = urllib.request.Request(
            SUMATRA_API_URL,
            headers={"User-Agent": "GazelCRM/1.5.6", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            rel = json.loads(resp.read())
        for asset in rel.get("assets", []):
            name = str(asset.get("name", "")).lower()
            if name.endswith(".zip") and "64" in name and "portable" not in name:
                url = str(asset.get("browser_download_url", "")).strip()
                if url and url not in urls:
                    urls.insert(0, url)
    except Exception:
        pass

    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GazelCRM/1.5.6"})
            with urllib.request.urlopen(req, timeout=240) as resp:
                zip_path.write_bytes(resp.read())
            with zipfile.ZipFile(zip_path) as zf:
                for name in zf.namelist():
                    if Path(name).name.lower() == "sumatrapdf.exe":
                        exe = TOOLS_DIR / "SumatraPDF.exe"
                        exe.write_bytes(zf.read(name))
                        zip_path.unlink(missing_ok=True)
                        return exe
        except Exception:
            continue
    try:
        zip_path.unlink(missing_ok=True)
    except Exception:
        pass
    return None


def _configured_printer() -> str:
    try:
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            return str(cfg.get("print_printer_name") or "").strip()
    except Exception:
        pass
    return ""


# ==================== ОЧЕРЕДЬ ПЕЧАТИ НА ДИСКЕ ====================

PRINT_QUEUE_REMOTE = "gazel_crm/print_queue"


def _disk_token() -> str:
    """Токен Яндекс Диска: integrations_config.json (ydisk_token), fallback sync_config.json (token)."""
    try:
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            tok = str((cfg or {}).get("ydisk_token") or "").strip()
            if tok:
                return tok
    except Exception:
        pass
    try:
        legacy = BASE_DIR / "sync_config.json"
        if legacy.exists():
            cfg = json.loads(legacy.read_text(encoding="utf-8"))
            return str((cfg or {}).get("token") or "").strip()
    except Exception:
        pass
    return ""


def queue_to_disk(pdf_bytes: bytes, doc_title: str = "GazelCRM") -> Dict[str, str]:
    """Кладёт PDF в очередь печати на Диске (gazel_crm/print_queue).
    Напечатает служба печати print_service.py на компьютере сервиса,
    даже если CRM запущена в другом месте. Возвращает {"ok": True, "file": имя}."""
    import urllib.parse
    from datetime import datetime as _dt

    tok = _disk_token()
    if not tok:
        return {"ok": False, "error": "Нет токена Яндекс Диска — проверьте Синхронизацию"}

    safe = re.sub(r"[^0-9A-Za-zА-Яа-я_() -]", "_", str(doc_title)).strip() or "GazelCRM"
    name = f"{safe}_{_dt.now():%Y%m%d_%H%M%S}.pdf"
    remote = f"{PRINT_QUEUE_REMOTE}/{name}"
    try:
        url = "https://cloud-api.yandex.net/v1/disk/resources/upload?" + urllib.parse.urlencode({
            "path": f"disk:/{remote.lstrip('/')}",
            "overwrite": "true",
        })
        req = urllib.request.Request(url, method="GET", headers={"Authorization": "OAuth " + tok})
        with urllib.request.urlopen(req, timeout=20) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        href = info.get("href")
        if not href:
            return {"ok": False, "error": "Диск не выдал ссылку для загрузки"}
        put = urllib.request.Request(href, data=pdf_bytes, method="PUT")
        with urllib.request.urlopen(put, timeout=120):
            pass
        return {"ok": True, "file": name}
    except Exception as e:
        return {"ok": False, "error": f"Не удалось загрузить в очередь печати: {e}"}


def print_pdf_bytes(pdf_bytes: bytes, doc_title: str = "GazelCRM") -> Dict[str, str]:
    """Печатает PDF на принтере этого компьютера. Возвращает {"ok": ...}."""
    if os.name != "nt":
        return {"ok": False, "error": "Печать в сервисе работает только на Windows"}

    safe_title = re.sub(r"[^0-9A-Za-zА-Яа-я_-]", "", doc_title) or "GazelCRM"
    tmp_path = Path(tempfile.gettempdir()) / f"gazel_print_{safe_title}_{int(time.time())}.pdf"
    tmp_path.write_bytes(pdf_bytes)

    printer = _configured_printer()
    try:
        exe = _sumatra_path() or _download_sumatra()
        if exe:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            cmd = [str(exe)]
            if printer:
                cmd += ["-print-to", printer]
            else:
                cmd += ["-print-to-default"]
            cmd += ["-silent", "-print-settings", "fit", str(tmp_path)]
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=120, creationflags=flags)
                if r.returncode == 0:
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                    return {"ok": True, "method": "SumatraPDF", "printer": printer or "по умолчанию"}
            except subprocess.TimeoutExpired:
                pass
            except Exception:
                pass

        # Резервный путь: системная команда «Печать» для PDF
        os.startfile(str(tmp_path), "print")
        return {"ok": True, "method": "system print verb", "printer": printer or "по умолчанию"}
    except Exception as e:
        return {"ok": False, "error": f"Не удалось напечатать: {e}"}
