"""Фабрика приложения ASB.

Точка входа — app.py в корне репозитория (`python app.py`) или WSGI:
    from asb import create_app
    app = create_app()
"""

from __future__ import annotations

import logging
import sys
from datetime import timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from flask import Flask, session

from .config import Settings, load_settings
from .db_durability import configure_sqlite, ensure_integrity
from .errors import register_error_handlers
from .extensions import db
from .schema import init_db
from .security import LoginRateLimiter, register_security
from .services.backup import rotate_backups, start_backup_scheduler, write_backup_file
from .services.licensing import LicenseService
from .services.receipts import start_receipt_scheduler

log = logging.getLogger("asb")

__version__ = "1.2.0"

MAX_UPLOAD_BYTES = 32 * 1024 * 1024  # JSON-бэкап базы


def configure_logging(settings: Settings) -> None:
    settings.logs_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("asb")
    root.setLevel(getattr(logging, settings.log_level, logging.INFO))
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        handler = RotatingFileHandler(
            settings.logs_dir / "asb.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s"))
        handler.setLevel(logging.INFO)
        root.addHandler(handler)


def _template_and_static(settings: Settings) -> tuple[str, str]:
    """В собранном PyInstaller-файле шаблоны лежат в sys._MEIPASS."""
    templates, static = settings.templates_dir, settings.static_dir
    if getattr(sys, "frozen", False):
        bundle = Path(getattr(sys, "_MEIPASS", settings.base_dir))
        if (bundle / "templates").is_dir():
            templates = bundle / "templates"
        if (bundle / "static").is_dir():
            static = bundle / "static"
    return str(templates), str(static)


def create_app(
    settings: Settings | None = None,
    *,
    testing: bool = False,
    start_background: bool | None = None,
) -> Flask:
    config = settings or load_settings()
    configure_logging(config)

    templates, static = _template_and_static(config)
    app = Flask(__name__, template_folder=templates, static_folder=static)
    app.config.update(
        SECRET_KEY=config.secret_key,
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{config.db_path}",
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.session_cookie_secure,
        PERMANENT_SESSION_LIFETIME=timedelta(days=config.session_days),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        TESTING=testing,
        ASB_SETTINGS=config,
    )
    config.instance_dir.mkdir(parents=True, exist_ok=True)
    config.backups_dir.mkdir(parents=True, exist_ok=True)

    # Проверка целостности до первого обращения к базе: повреждённый файл откладываем,
    # рабочую базу поднимаем из последнего бэкапа (регламентная операция, как в 1С).
    integrity = "skipped"
    if config.integrity_check:
        integrity = ensure_integrity(config)
        if integrity in ("restored", "failed"):
            log.warning("Состояние базы при старте: %s", integrity)
    app.config["ASB_INTEGRITY_STATUS"] = integrity

    db.init_app(app)

    app.extensions["asb_license"] = LicenseService(config)
    app.extensions["asb_limiter"] = LoginRateLimiter(config.login_max_tries, config.login_lock_minutes)
    app.extensions["asb_limiter_register"] = LoginRateLimiter(
        max(10, config.login_max_tries * 4), config.login_lock_minutes
    )

    from .blueprints import admin, auth, finance, licensing, orders, pages, payments, products

    for module in (auth, licensing, pages, products, orders, finance, admin, payments):
        app.register_blueprint(module.bp)

    @app.context_processor
    def inject_user():
        return {
            "current_role": session.get("role"),
            "is_director": session.get("role") == "director",
        }

    register_error_handlers(app)
    register_security(app)

    with app.app_context():
        configure_sqlite(
            db.engine,
            synchronous=config.sqlite_synchronous,
            busy_timeout_ms=config.sqlite_busy_timeout_ms,
        )
        init_db(config)

    if start_background is None:
        start_background = not testing
    if start_background:
        app.extensions["asb_backup_scheduler"] = start_backup_scheduler(app, config)
        app.extensions["asb_receipt_scheduler"] = start_receipt_scheduler(
            app, config.receipt_interval_seconds
        )
    else:
        write_backup_file(config)
        rotate_backups(config)

    log.info("ASB запущен: база %s, каталог %s, legacy-ключи: %s",
             config.db_path, config.base_dir, config.allow_legacy_keys)
    return app
