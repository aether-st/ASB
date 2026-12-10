#!/usr/bin/env python3
"""Сборка ILB в один исполняемый файл (PyInstaller).

Что делает:
  1. проверяет наличие PyInstaller;
  2. вшивает папку templates/ внутрь бинарника (app.py читает её из sys._MEIPASS);
  3. собирает app.py в один файл (onefile, console);
  4. готовый файл появляется в dist/.

Запуск сборки:
    python build.py            # сборка
    python build.py --clean    # сначала удалить build/ и dist/

Запуск собранного приложения:
    ./dist/ILB                # Linux/macOS
    dist\\ILB.exe             # Windows

Важно:
  * .env НЕ вшивается в бинарник (в нём секреты). Положите .env рядом с собранным
    файлом или в рабочую папку, откуда запускаете: FLASK_SECRET_KEY,
    LICENSE_SECRET_SALT, DIRECTOR_PASSWORD, STAFF_PASSWORD, YOOKASSA_*.
  * Рядом с местом запуска создаются рабочие файлы: ilb.db (instance/),
    license.key, users.json, backups/.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENTRY = ROOT / "app.py"
NAME = "ILB"
SEP = os.pathsep  # ':' на Unix, ';' на Windows


def fail(message: str) -> None:
    print(f"❌ {message}")
    sys.exit(1)


def check_pyinstaller() -> None:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        fail("PyInstaller не установлен. Установите: pip install pyinstaller")


def clean() -> None:
    for path in (ROOT / "build", ROOT / "dist"):
        if path.exists():
            print(f"🧹 Удаляю {path.name}/")
            shutil.rmtree(path)


def main() -> None:
    if not ENTRY.exists():
        fail(f"Не найден входной файл: {ENTRY}")
    if not (ROOT / "templates").is_dir():
        fail("Не найдена папка templates/ — без неё интерфейс не соберётся")

    check_pyinstaller()
    if "--clean" in sys.argv:
        clean()

    args = [
        sys.executable, "-m", "PyInstaller",
        str(ENTRY),
        "--name", NAME,
        "--onefile",
        "--console",
        "--noconfirm",
        "--clean",
        # Шаблоны Flask: app.py берёт их из sys._MEIPASS
        "--add-data", f"{ROOT / 'templates'}{SEP}templates",
        # SQLAlchemy тянет диалекты динамически
        "--hidden-import", "sqlalchemy.dialects.sqlite",
        "--hidden-import", "sqlalchemy.sql.default_comparator",
        "--collect-submodules", "sqlalchemy.dialects",
        "--exclude-module", "tkinter",
        "--exclude-module", "matplotlib",
    ]

    print("📦 Сборка ILB...")
    result = subprocess.run(args, cwd=ROOT)
    if result.returncode != 0:
        fail("PyInstaller завершился с ошибкой")

    exe = ROOT / "dist" / (NAME + (".exe" if os.name == "nt" else ""))
    size_mb = exe.stat().st_size / (1024 * 1024) if exe.exists() else 0
    print(f"\n✅ Готово: {exe}  ({size_mb:.1f} МБ)")
    print("   Не забудьте положить .env рядом с файлом (секреты в бинарник не вшиваются).")


if __name__ == "__main__":
    main()
