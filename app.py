#!/usr/bin/env python3
"""ASB — учёт для малого бизнеса. Точка входа.

Запуск:
    python app.py            # обычный запуск (локально, http://127.0.0.1:5000)
    ASB_PORT=8080 python app.py

Вся логика — в пакете asb/ (см. asb/__init__.py::create_app).
"""

from __future__ import annotations

import logging
from threading import Timer
from webbrowser import open_new

from asb import create_app
from asb.config import load_settings

log = logging.getLogger("asb")

settings = load_settings()
app = create_app(settings)


def open_browser() -> None:
    open_new(f"http://{settings.host}:{settings.port}")


if __name__ == "__main__":
    Timer(1.5, open_browser).start()
    app.run(host=settings.host, port=settings.port, debug=False, use_reloader=False, threaded=True)
