from pathlib import Path
import py_compile
import re
import shutil
import subprocess
import sys

# Версию можно передать аргументом: python build_release_v156.py 1.5.7
NEW_VERSION = (sys.argv[1].lstrip("vV") if len(sys.argv) > 1 else "1.5.6")

ROOT = Path(".")
APP_DIR = ROOT / "app"
UPDATER_PY = APP_DIR / "updater.py"
BASE_HTML = APP_DIR / "templates" / "base.html"
BUILD_BAT = ROOT / "build.bat"
GITIGNORE = ROOT / ".gitignore"
SETUP_ISS_CANDIDATES = [ROOT / "setup.iss", ROOT / "installer" / "setup.iss"]

for p in (APP_DIR, UPDATER_PY, BASE_HTML, BUILD_BAT):
    if not p.exists():
        print(f"Ошибка: файл {p} не найден. Запустите скрипт из C:\\gazel_crm")
        sys.exit(1)

# 1. Проверка синтаксиса Python
for py_file in (
    APP_DIR / "models.py",
    APP_DIR / "main.py",
    APP_DIR / "auth.py",
    UPDATER_PY,
    APP_DIR / "integrations.py",
    APP_DIR / "warehouse_import.py",
    ROOT / "desktop.py",
):
    if py_file.exists():
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as err:
            print(f"[ОШИБКА СИНТАКСИСА] {py_file}:\n{err}")
            sys.exit(1)
print("[OK] Проверка синтаксиса Python пройдена")

# 2. Защита личных файлов в .gitignore
gi_text = GITIGNORE.read_text(encoding="utf-8") if GITIGNORE.exists() else ""
for entry in ("integrations_config.json", "sync_config.json", "gazel.db*", "app/static/stamps/*"):
    if entry not in gi_text.splitlines():
        gi_text = gi_text.rstrip() + ("\n" if gi_text.strip() else "") + entry + "\n"
GITIGNORE.write_text(gi_text, encoding="utf-8")

# 3. Обновление версии до v1.5.6
base_text = BASE_HTML.read_text(encoding="utf-8")
base_text = re.sub(r">v\d+\.\d+\.\d+<", f">v{NEW_VERSION}<", base_text)
BASE_HTML.write_text(base_text, encoding="utf-8")

upd_text = UPDATER_PY.read_text(encoding="utf-8")
upd_text = re.sub(r'APP_VERSION\s*=\s*["\'][^"\']+["\']', f'APP_VERSION = "{NEW_VERSION}"', upd_text, count=1)
UPDATER_PY.write_text(upd_text, encoding="utf-8")

found_iss = None
for iss_path in SETUP_ISS_CANDIDATES:
    if iss_path.exists():
        iss_text = iss_path.read_text(encoding="utf-8")
        iss_text = re.sub(r"AppVersion=.*", f"AppVersion={NEW_VERSION}", iss_text, count=1)
        if "integrations_config.json" not in iss_text and "sync_config.json" in iss_text:
            iss_text = iss_text.replace("sync_config.json", "sync_config.json,integrations_config.json", 1)
        iss_path.write_text(iss_text, encoding="utf-8")
        found_iss = iss_path
        break
print(f"[OK] Версия обновлена: v{NEW_VERSION}")

# 4. Очистка временных .bak-файлов кода (базу gazel.db* не трогаем)
removed = 0
for pattern in ("*.py.bak*", "*.iss.bak*", "*.bat.bak*", "*.spec.bak*", "app/*.py.bak*", "app/templates/*.html.bak*"):
    for bak_file in ROOT.glob(pattern):
        try:
            bak_file.unlink()
            removed += 1
        except OSError:
            pass
if removed:
    print(f"[OK] Удалено временных .bak-файлов кода: {removed}")

# 5. Сборка PyInstaller
print("\n[1/2] Запускаю сборку приложения (build.bat)...")
res_build = subprocess.run(["cmd", "/c", str(BUILD_BAT)], check=False)
if res_build.returncode != 0:
    print(f"[ОШИБКА] build.bat завершился с кодом {res_build.returncode}.")
    sys.exit(res_build.returncode)

# Удаляем личные данные из dist перед упаковкой установщика
dist_dir = ROOT / "dist" / "GazelCRM"
for leaked in ("integrations_config.json", "sync_config.json", "gazel.db"):
    leaked_path = dist_dir / leaked
    if leaked_path.exists():
        leaked_path.unlink()
        print(f"[SAFE] Удалён личный файл из dist\\GazelCRM: {leaked}")

stamps_dist = dist_dir / "app" / "static" / "stamps"
if stamps_dist.exists():
    shutil.rmtree(stamps_dist, ignore_errors=True)

print("[OK] dist\\GazelCRM\\GazelCRM.exe собран.")

# 6. Компиляция установщика Inno Setup
iscc_candidates = [
    shutil.which("ISCC"),
    shutil.which("iscc"),
    r"C:\Program Files (x86)\Inno Setup 7\ISCC.exe",
    r"C:\Program Files\Inno Setup 7\ISCC.exe",
    r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    r"C:\Program Files\Inno Setup 6\ISCC.exe",
    str(Path.home() / r"AppData\Local\Programs\Inno Setup 7\ISCC.exe"),
    str(Path.home() / r"AppData\Local\Programs\Inno Setup 6\ISCC.exe"),
]
iscc_exe = next((p for p in iscc_candidates if p and Path(p).exists()), None)

if found_iss and iscc_exe:
    print(f"\n[2/2] Компилирую установщик ({iscc_exe})...")
    res_iss = subprocess.run([iscc_exe, str(found_iss)], check=False)
    if res_iss.returncode != 0:
        print(f"[ОШИБКА] Inno Setup завершился с кодом {res_iss.returncode}.")
        sys.exit(res_iss.returncode)

    setup_out = ROOT / "installer" / "GazelCRM_Setup.exe"
    if setup_out.exists():
        size_mb = setup_out.stat().st_size / (1024 * 1024)
        print(f"\n[ГОТОВО] Установщик v{NEW_VERSION} собран: {setup_out.resolve()} ({size_mb:.1f} МБ)")
else:
    print("\n[!] Компилятор ISCC.exe не найден автоматически. Откройте setup.iss в Inno Setup Compiler и нажмите Ctrl + F9.")