import json
import os
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

APP_VERSION = "1.1.0"
GITHUB_REPO = "macsud653-boop/GITHUB_REPO_GAZEL"
HEADERS = {
    "Accept": "application/vnd.github+json",
    "User-Agent": "GazelCRM-Updater",
}


def _parse_version(v: str) -> tuple:
    clean = v.strip().lstrip("vV")
    parts = []
    for p in clean.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def check_for_updates() -> dict:
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"ok": False, "error": "Релизы на GitHub пока не найдены"}
        return {"ok": False, "error": f"Ошибка GitHub ({e.code})"}
    except Exception as e:
        return {"ok": False, "error": f"Нет связи с GitHub: {e}"}

    latest_tag = data.get("tag_name", "").strip()
    if not latest_tag:
        return {"ok": False, "error": "Не удалось определить версию релиза"}

    download_url = None
    for asset in data.get("assets", []):
        if asset.get("name", "").lower().endswith(".exe"):
            download_url = asset.get("browser_download_url")
            break

    has_update = _parse_version(latest_tag) > _parse_version(APP_VERSION)

    return {
        "ok": True,
        "current_version": APP_VERSION,
        "latest_version": latest_tag.lstrip("vV"),
        "has_update": has_update,
        "download_url": download_url,
        "notes": data.get("body", ""),
    }


def download_and_run_installer(download_url: str) -> dict:
    try:
        tmp_path = Path(tempfile.gettempdir()) / "GazelCRM_Setup_Update.exe"
        req = urllib.request.Request(download_url, headers={"User-Agent": "GazelCRM-Updater"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp_path, "wb") as f:
            while True:
                chunk = r.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)

        def _launch_and_exit():
            time.sleep(1.0)
            subprocess.Popen([str(tmp_path)], shell=False)
            os._exit(0)

        threading.Thread(target=_launch_and_exit, daemon=True).start()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": f"Ошибка скачивания: {e}"}