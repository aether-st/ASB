#!/usr/bin/env python3
"""ASB — учёт для малого бизнеса. Точка входа.

Запуск:
    python app.py            # обычный запуск (локально, http://127.0.0.1:5000)
    ASB_PORT=8080 python app.py

Вся логика — в пакете asb/ (см. asb/__init__.py::create_app).

В собранном виде (PyInstaller, Windows) приложение работает **без консольного окна**:
если запуск не удался, пользователь видит обычный диалог с ошибкой, а подробности
пишутся в ``logs/asb.log`` рядом с программой.
"""

from __future__ import annotations

import logging
import os
import sys
from threading import Timer
from webbrowser import open_new

from asb import create_app
from asb.config import load_settings

log = logging.getLogger("asb")

settings = load_settings()


def ensure_streams() -> None:
    """Подставить файл вместо отсутствующих stdout/stderr.

    В windowed-сборке PyInstaller (Windows, без консольного окна) ``sys.stdout`` и
    ``sys.stderr`` равны ``None``, и любое сообщение logging или print роняет процесс.
    Пишем такие сообщения в ``logs/console.log`` рядом с программой.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        settings.logs_dir.mkdir(parents=True, exist_ok=True)
        sink = open(settings.logs_dir / "console.log", "a", encoding="utf-8", errors="replace")
    except OSError:  # pragma: no cover - каталог недоступен для записи
        return
    if sys.stdout is None:
        sys.stdout = sink
    if sys.stderr is None:
        sys.stderr = sink


ensure_streams()

# Коды «порт уже занят»: POSIX и Windows.
PORT_BUSY_ERRNOS = (48, 98, 10048)


def show_message(title: str, message: str) -> None:
    """Сообщить об ошибке так, чтобы это увидел обычный пользователь.

    В Windows-сборке консоли нет, поэтому print() никто не прочитает — показываем
    системный диалог. В остальных случаях пишем в stderr.
    """
    log.error("%s: %s", title, message)
    if os.name == "nt" and getattr(sys, "frozen", False):
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(None, message, title, 0x10)  # MB_ICONERROR
        except Exception as exc:  # pragma: no cover - диалог может быть недоступен
            log.warning("Не удалось показать диалог с ошибкой: %s", exc)
        return
    print(f"{title}: {message}", file=sys.stderr)


def open_browser() -> None:
    open_new(f"http://{settings.host}:{settings.port}")


def build_app():
    """Создать приложение; при ошибке показать диалог и вернуть None."""
    try:
        return create_app(settings)
    except Exception as exc:  # показываем пользователю любую ошибку запуска
        show_message(
            "ASB — ошибка запуска",
            "Не удалось запустить программу.\n\n"
            f"{exc}\n\n"
            f"Подробности: {settings.logs_dir / 'asb.log'}",
        )
        return None


app = build_app()


def main() -> int:
    if app is None:
        return 1
    Timer(1.5, open_browser).start()
    try:
        app.run(host=settings.host, port=settings.port, debug=False, use_reloader=False, threaded=True)
    except KeyboardInterrupt:
        log.info("ASB остановлен (Ctrl+C)")
        return 0
    except OSError as exc:
        if getattr(exc, "errno", None) in PORT_BUSY_ERRNOS:
            # Самый частый случай: пользователь запустил второй экземпляр.
            # Это не ошибка — просто показываем окно уже работающей программы.
            open_browser()
            show_message(
                "ASB уже запущен",
                "Программа уже работает на этом компьютере — открыл её окно в браузере.\n\n"
                "Останавливать и запускать заново не нужно. Чтобы завершить работу, "
                "нажмите «Завершить» в верхней панели.",
            )
            return 0
        show_message("ASB — ошибка запуска", f"Не удалось занять порт {settings.port}:\n{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
