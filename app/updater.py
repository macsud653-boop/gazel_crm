import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

APP_VERSION = "1.6.1"
GITHUB_REPO = "macsud653-boop/GITHUB_REPO_GAZEL"

WEB_HEADERS = {
    "User-Agent": f"GazelCRM-Updater/{APP_VERSION} (Windows NT 10.0; Win64; x64)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
API_HEADERS = {
    "User-Agent": f"GazelCRM-Updater/{APP_VERSION}",
    "Accept": "application/vnd.github+json",
}


def _parse_ver(v: str) -> tuple:
    nums = re.findall(r"\d+", (v or "").lstrip("vV"))
    return tuple(int(x) for x in nums) if nums else (0,)


def _check_via_web_fallback() -> dict:
    """Резервная проверка последнего релиза через веб-редирект GitHub (без API-лимита 403)."""
    latest_url = f"https://github.com/{GITHUB_REPO}/releases/latest"
    req = urllib.request.Request(latest_url, headers=WEB_HEADERS)
    with urllib.request.urlopen(req, timeout=12) as resp:
        final_url = resp.geturl()

    m = re.search(r"/releases/tag/([^/?#]+)", final_url)
    if not m:
        return {"ok": False, "error": "Релизы на GitHub пока не опубликованы"}

    tag = m.group(1)
    latest_ver = tag.lstrip("vV")
    has_update = _parse_ver(latest_ver) > _parse_ver(APP_VERSION)

    download_url = ""
    if has_update:
        assets_url = f"https://github.com/{GITHUB_REPO}/releases/expanded_assets/{tag}"
        try:
            a_req = urllib.request.Request(assets_url, headers=WEB_HEADERS)
            with urllib.request.urlopen(a_req, timeout=12) as a_resp:
                html = a_resp.read().decode("utf-8", errors="ignore")
            exe_match = re.search(r'href="(/[^"]+/releases/download/[^"]+\.exe)"', html, re.IGNORECASE)
            if exe_match:
                download_url = "https://github.com" + exe_match.group(1)
        except Exception:
            download_url = f"https://github.com/{GITHUB_REPO}/releases/download/{tag}/GazelCRM_Setup.exe"

    return {
        "ok": True,
        "has_update": has_update,
        "current_version": APP_VERSION,
        "latest_version": latest_ver,
        "download_url": download_url,
    }


def check_for_updates() -> dict:
    api_url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    try:
        req = urllib.request.Request(api_url, headers=API_HEADERS)
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        tag = (data.get("tag_name") or "").strip()
        latest_ver = tag.lstrip("vV")
        has_update = _parse_ver(latest_ver) > _parse_ver(APP_VERSION)

        download_url = ""
        for asset in data.get("assets") or []:
            name = (asset.get("name") or "").lower()
            if name.endswith(".exe"):
                download_url = asset.get("browser_download_url") or ""
                break

        return {
            "ok": True,
            "has_update": has_update,
            "current_version": APP_VERSION,
            "latest_version": latest_ver,
            "download_url": download_url,
        }
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            try:
                return _check_via_web_fallback()
            except Exception as web_err:
                return {"ok": False, "error": f"Ошибка GitHub ({e.code}): {web_err}"}
        if e.code == 404:
            return {"ok": False, "error": "Релиз не найден (404) — проверьте доступность репозитория"}
        return {"ok": False, "error": f"Ошибка GitHub ({e.code})"}
    except Exception:
        try:
            return _check_via_web_fallback()
        except Exception as e:
            return {"ok": False, "error": f"Нет связи с GitHub: {e}"}


def download_and_run_installer(download_url: str) -> dict:
    try:
        tmp_path = os.path.join(tempfile.gettempdir(), "GazelCRM_Setup_update.exe")
        req = urllib.request.Request(download_url, headers=WEB_HEADERS)
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp_path, "wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)

        subprocess.Popen([tmp_path], shell=False)
        os._exit(0)
    except Exception as e:
        return {"ok": False, "error": f"Ошибка скачивания: {e}"}


# ===== Фоновая авто-проверка обновлений (плашка в сайдбаре) =====
LAST_CHECK: dict = {}

def get_last_check() -> dict:
    """Кэш последней фоновой проверки (для /api/update/status, без запроса в сеть)."""
    return dict(LAST_CHECK)

def _run_scheduled_check():
    try:
        result = check_for_updates()
    except Exception as e:
        result = {"ok": False, "error": f"Ошибка фоновой проверки: {e}"}
    LAST_CHECK.clear()
    LAST_CHECK.update(result)
    if result.get("has_update"):
        print(f"[updater] Доступно обновление: v{result.get('latest_version')}")

def start_auto_check(interval_hours: float = 6.0):
    """Проверка обновлений при старте CRM и далее каждые interval_hours часов (daemon-поток)."""
    def _loop():
        _run_scheduled_check()
        interval = max(0.5, float(interval_hours)) * 3600.0
        while True:
            time.sleep(interval)
            _run_scheduled_check()
    t = threading.Thread(target=_loop, daemon=True, name="updater-auto-check")
    t.start()
    return t
