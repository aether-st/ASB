#!/usr/bin/env python3
"""Сборка ASB в один исполняемый файл (PyInstaller).

Что делает:
  1. проверяет наличие PyInstaller;
  2. вшивает папку templates/ и static/ внутрь бинарника (приложение читает их из sys._MEIPASS);
  3. собирает app.py в один файл: на Windows — без консольного окна и с иконкой
     assets/asb.ico, на Linux — в консольном режиме (иконка в ELF не встраивается);
  4. готовый файл появляется в dist/.

Запуск сборки:
    python build.py            # сборка
    python build.py --clean    # сначала удалить build/ и dist/

Запуск собранного приложения:
    ./dist/ASB                # Linux/macOS
    dist\\ASB.exe             # Windows

Важно:
  * .env НЕ вшивается в бинарник (в нём секреты). Положите .env рядом с собранным
    файлом или в рабочую папку, откуда запускаете: FLASK_SECRET_KEY,
    LICENSE_SECRET_SALT, DIRECTOR_PASSWORD, STAFF_PASSWORD, ASB_LICENSE_PUBKEYS,
    YOOKASSA_*. Если .env нет — секреты сгенерируются автоматически при первом запуске.
  * Рядом с местом запуска создаются рабочие файлы: instance/asb.db, license.key,
    users.json, backups/, logs/.
"""

from __future__ import annotations

import os
import shutil
import subprocess  # nosec B404 - сборка запускает PyInstaller, внешних данных здесь нет
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENTRY = ROOT / "app.py"
NAME = "ASB"
SEP = os.pathsep  # ':' на Unix, ';' на Windows
ICON = ROOT / "assets" / "asb.ico"


def use_utf8_console() -> None:
    """Переключить вывод в UTF-8.

    На Windows консоль по умолчанию отдаёт cp1252/cp866, и печать эмодзи или «ёлочек»
    падает с UnicodeEncodeError — в том числе при перенаправлении вывода в файл или
    в лог сборки. Проверено Windows-сборкой в CI.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:  # pragma: no cover - очень старый интерпретатор
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):  # pragma: no cover - поток уже закрыт/не поддерживает
            pass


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
    use_utf8_console()
    if not ENTRY.exists():
        fail(f"Не найден входной файл: {ENTRY}")
    for folder in ("templates", "static"):
        if not (ROOT / folder).is_dir():
            fail(f"Не найдена папка {folder}/ — без неё интерфейс не соберётся")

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
        # Шаблоны и статика Flask: app.py берёт их из sys._MEIPASS
        "--add-data", f"{ROOT / 'templates'}{SEP}templates",
        "--add-data", f"{ROOT / 'static'}{SEP}static",
        # SQLAlchemy тянет диалекты динамически
        "--hidden-import", "sqlalchemy.dialects.sqlite",
        "--hidden-import", "sqlalchemy.sql.default_comparator",
        "--collect-submodules", "sqlalchemy.dialects",
        "--exclude-module", "tkinter",
        "--exclude-module", "matplotlib",
    ]

    # Иконка и отсутствие консольного окна — только для Windows-сборки.
    # На Linux PyInstaller конвертирует .ico через Pillow (лишняя зависимость),
    # а иконку в ELF всё равно не встраивает.
    if os.name == "nt":
        args.append("--noconsole")
        if ICON.is_file():
            args.append(f"--icon={ICON}")
        else:
            print(f"⚠️  Иконка {ICON} не найдена — собираю без неё")

    print("📦 Сборка ASB...")
    result = subprocess.run(args, cwd=ROOT, check=False)  # noqa: S603  # nosec B603 - фиксированная команда сборки
    if result.returncode != 0:
        fail("PyInstaller завершился с ошибкой")

    exe = ROOT / "dist" / (NAME + (".exe" if os.name == "nt" else ""))
    size_mb = exe.stat().st_size / (1024 * 1024) if exe.exists() else 0
    print(f"\n✅ Готово: {exe}  ({size_mb:.1f} МБ)")
    print("   Не забудьте положить .env рядом с файлом (секреты в бинарник не вшиваются).")
    if os.name == "nt":
        print("   Windows-сборка запускается без консольного окна; ошибки показываются")
        print("   системным диалогом, подробности пишутся в logs/asb.log.")


if __name__ == "__main__":
    main()
