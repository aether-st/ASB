"""Инициализация и миграции схемы БД.

Схема совместима со старыми базами: недостающие колонки добавляются, данные не
пересоздаются. Версия схемы хранится в служебной таблице schema_meta.
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text
from werkzeug.security import generate_password_hash

from .extensions import db
from .models import Account

log = logging.getLogger("asb.schema")

SCHEMA_VERSION = 3

# (таблица, колонка, DDL) — колонки, добавленные после первых релизов
LEGACY_COLUMNS = (
    ("product", "barcode", "ALTER TABLE product ADD COLUMN barcode VARCHAR(50)"),
    ("order", "payment", 'ALTER TABLE "order" ADD COLUMN payment VARCHAR(20) DEFAULT "cash"'),
    ("order", "profit", 'ALTER TABLE "order" ADD COLUMN profit FLOAT DEFAULT 0'),
    ("order", "created_by", 'ALTER TABLE "order" ADD COLUMN created_by VARCHAR(50) DEFAULT ""'),
)

ACCOUNTS_SEED = (
    ("cash", "Касса"),
    ("bank", "Расчётный счёт"),
    ("terminal", "Терминал"),
)

# Журнал регистрации неприкосновенен: правки и удаление запрещены на уровне БД,
# поэтому «подчистить» историю нельзя даже прямым SQL (как в 1С).
AUDIT_GUARDS = (
    (
        "audit_log_no_update",
        "CREATE TRIGGER IF NOT EXISTS audit_log_no_update BEFORE UPDATE ON audit_log "
        "BEGIN SELECT RAISE(ABORT, 'журнал регистрации нельзя изменять'); END",
    ),
    (
        "audit_log_no_delete",
        "CREATE TRIGGER IF NOT EXISTS audit_log_no_delete BEFORE DELETE ON audit_log "
        "BEGIN SELECT RAISE(ABORT, 'журнал регистрации нельзя удалять'); END",
    ),
)


def _columns(table: str) -> list[str]:
    inspector = sa_inspect(db.engine)
    if table not in inspector.get_table_names():
        return []
    return [column["name"] for column in inspector.get_columns(table)]


def _ensure_legacy_columns() -> None:
    for table, column, ddl in LEGACY_COLUMNS:
        columns = _columns(table)
        if columns and column not in columns:
            log.info("Миграция: добавляю %s.%s", table, column)
            db.session.execute(text(ddl))
            db.session.commit()


def _schema_version() -> int:
    db.session.execute(text("CREATE TABLE IF NOT EXISTS schema_meta (version INTEGER NOT NULL)"))
    db.session.commit()
    row = db.session.execute(text("SELECT version FROM schema_meta LIMIT 1")).fetchone()
    return int(row[0]) if row else 0


def _stamp_version(version: int) -> None:
    db.session.execute(text("DELETE FROM schema_meta"))
    db.session.execute(text("INSERT INTO schema_meta (version) VALUES (:v)"), {"v": version})
    db.session.commit()


def _install_audit_guards() -> None:
    """Запретить изменение/удаление записей журнала регистрации на уровне БД."""
    for name, ddl in AUDIT_GUARDS:
        db.session.execute(text(ddl))
        log.debug("Правило журнала активно: %s", name)
    db.session.commit()


def init_db(settings) -> None:
    """Создать/обновить схему и зачатки справочников. Идемпотентно."""
    db.create_all()
    _ensure_legacy_columns()
    _install_audit_guards()

    if Account.query.count() == 0:
        db.session.add_all([Account(name=name, title=title, opening=0) for name, title in ACCOUNTS_SEED])
        db.session.commit()
        log.info("Созданы счёта по умолчанию: касса, расчётный счёт, терминал")

    _bootstrap_users(settings)

    version = _schema_version()
    if version != SCHEMA_VERSION:
        log.info("Версия схемы: %s -> %s", version, SCHEMA_VERSION)
        _stamp_version(SCHEMA_VERSION)


def _bootstrap_users(settings) -> None:
    """Создать users.json с директором и продавцом (пароли из .env или сгенерированные)."""
    from .services.users import save_users

    if settings.users_file.exists():
        return
    data = {
        "users": [
            {
                "username": "director",
                "password_hash": generate_password_hash(settings.director_password),
                "role": "director",
            },
            {
                "username": "staff",
                "password_hash": generate_password_hash(settings.staff_password),
                "role": "staff",
            },
        ]
    }
    save_users(settings, data)
    log.info("Созданы пользователи по умолчанию: director, staff (пароли из .env)")
