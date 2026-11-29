from pathlib import Path

# 1. Защищаем create_all в app/main.py от гонки при первом запуске
main_path = Path("app/main.py")
main_text = main_path.read_text(encoding="utf-8")

old_create = "models.Base.metadata.create_all(bind=engine)"
new_create = (
    "try:\n"
    "    models.Base.metadata.create_all(bind=engine, checkfirst=True)\n"
    "except Exception:\n"
    "    pass"
)

if "checkfirst=True" not in main_text and old_create in main_text:
    main_text = main_text.replace(old_create, new_create, 1)
    main_path.write_text(main_text, encoding="utf-8")
    print("OK: app/main.py защищён от повторного создания таблиц")
else:
    print("SKIP: app/main.py уже обновлён или строка отличается")

# 2. Добавляем freeze_support() в desktop.py (обязательно для PyInstaller на Windows)
desk_path = Path("desktop.py")
desk_text = desk_path.read_text(encoding="utf-8")

if "freeze_support" not in desk_text:
    desk_text = "import multiprocessing\n" + desk_text
    desk_text = desk_text.replace(
        'if __name__ == "__main__":',
        'if __name__ == "__main__":\n    multiprocessing.freeze_support()',
        1,
    )
    desk_path.write_text(desk_text, encoding="utf-8")
    print("OK: freeze_support() добавлен в desktop.py")
else:
    print("SKIP: desktop.py уже обновлён")