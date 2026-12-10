"""Надёжность «как в 1С»: WAL, ссылочная целостность, проверка базы, неприкосновенный журнал."""

from __future__ import annotations

import io
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from asb import create_app
from asb.db_durability import ensure_integrity, journal_mode, quick_check
from asb.extensions import db as database
from asb.models import AuditLog
from asb.services.backup import write_backup_file


def test_wal_and_pragmas_are_enabled(app, settings):
    assert journal_mode(settings.db_path) == "wal"
    with app.app_context():
        assert database.session.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert str(database.session.execute(text("PRAGMA journal_mode")).scalar()).lower() == "wal"
        assert str(database.session.execute(text("PRAGMA synchronous")).scalar()) in ("2", "FULL")


def test_foreign_keys_are_enforced(app):
    """Ссылочная целостность: проводка на несуществующий счёт не пройдёт."""
    with app.app_context():
        with pytest.raises(IntegrityError):
            database.session.execute(
                text("INSERT INTO cash_tx (account_id, type, amount, category, note, created_at) "
                     "VALUES (999, 'in', 10, 'тест', 'тест', :now)"),
                {"now": datetime.now().isoformat(sep=" ", timespec="seconds")},
            )
            database.session.commit()
        database.session.rollback()


def test_audit_journal_is_append_only(app, director):
    """Журнал регистрации нельзя ни изменить, ни удалить — даже прямым SQL."""
    director.post("/api/products", json={"name": "Товар", "price": 10, "stock": 1})
    with app.app_context():
        row = AuditLog.query.order_by(AuditLog.id.desc()).first()
        assert row is not None

        with pytest.raises(IntegrityError):
            database.session.execute(text("UPDATE audit_log SET action='подделка' WHERE id=:id"), {"id": row.id})
            database.session.commit()
        database.session.rollback()

        with pytest.raises(IntegrityError):
            database.session.execute(text("DELETE FROM audit_log WHERE id=:id"), {"id": row.id})
            database.session.commit()
        database.session.rollback()

        assert AuditLog.query.filter_by(action="подделка").count() == 0


def test_integrity_check_ok_on_healthy_database(settings, app):
    ok, problem = quick_check(settings.db_path)
    assert ok, problem
    assert ensure_integrity(settings) == "ok"


def test_corrupted_database_is_restored_from_backup(settings, app):
    """База повреждена → при старте откладывается в сторону и поднимается из бэкапа."""
    with app.app_context():
        from asb.models import Product

        database.session.add(Product(name="До аварии", price=100, stock=3))
        database.session.commit()

    # свежий бэкап, содержащий товар
    for stale in settings.backups_dir.glob("asb_*.db"):
        stale.unlink()
    assert write_backup_file(settings) is not None

    for suffix in ("-wal", "-shm"):
        Path(str(settings.db_path) + suffix).unlink(missing_ok=True)
    with settings.db_path.open("r+b") as handle:
        handle.truncate(200)

    assert ensure_integrity(settings) == "restored"
    assert list(settings.instance_dir.glob("*.corrupt-*")), "повреждённая база должна сохраняться для разбора"

    connection = sqlite3.connect(settings.db_path)
    try:
        names = [row[0] for row in connection.execute("SELECT name FROM product").fetchall()]
    finally:
        connection.close()
    assert names == ["До аварии"]


def test_missing_database_is_created_without_recovery(settings, tmp_path):
    assert ensure_integrity(settings) == "created"


def test_backup_is_a_valid_consistent_copy(settings, app, director):
    director.post("/api/products", json={"name": "Кофе", "price": 100, "stock": 2})
    for stale in settings.backups_dir.glob("asb_*.db"):
        stale.unlink()
    target = write_backup_file(settings)
    assert target is not None
    connection = sqlite3.connect(target)
    try:
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT COUNT(*) FROM product").fetchone()[0] == 1
    finally:
        connection.close()


def test_backup_scheduler_interval_from_settings(settings, tmp_path):
    settings.backup_interval_hours = 1
    application = create_app(settings, testing=True, start_background=True)
    scheduler = application.extensions["asb_backup_scheduler"]
    assert scheduler.settings.backup_interval_hours == 1
    scheduler.stop()


def test_director_sees_journal_and_staff_does_not(director, staff):
    director.post("/api/products", json={"name": "Чай", "price": 10, "stock": 1})
    assert staff.get("/api/audit").status_code == 403

    rows = director.get("/api/audit").get_json()
    actions = {row["action"] for row in rows}
    assert {"login", "product_create"} <= actions
    assert any(row["username"] == "director" for row in rows)


def test_journal_records_price_change_with_old_and_new_value(director):
    product_id = director.post("/api/products", json={"name": "Кофе", "price": 100, "stock": 1}).get_json()["id"]
    director.put(f"/api/products/{product_id}", json={"price": 150})

    rows = director.get("/api/audit?action=product_update").get_json()
    assert rows and "[100.0, 150.0]" in rows[0]["details"]


def test_journal_csv_export(director):
    response = director.get("/api/audit/export")
    assert response.status_code == 200
    text_data = response.get_data(as_text=True)
    assert text_data.startswith("\ufeffдата;пользователь;действие")
    assert "login" in text_data


def test_journal_filters_and_limits(director):
    director.post("/api/products", json={"name": "A", "price": 1, "stock": 1})
    director.post("/api/products", json={"name": "B", "price": 1, "stock": 1})
    assert len(director.get("/api/audit?action=product_create&limit=1").get_json()) == 1
    assert director.get("/api/audit?limit=not-a-number").status_code == 200
    assert director.get("/api/audit?username=nobody").get_json() == []


def test_staff_cannot_delete_finance_operations_or_users(staff):
    assert staff.delete("/api/finance/tx/1").status_code == 403
    assert staff.delete("/api/users/director").status_code == 403
    assert staff.post("/api/finance/tx", json={"account_id": 1, "type": "in", "amount": 1}).status_code == 403


def test_restore_keeps_journal(app, director):
    """Восстановление базы из бэкапа не стирает историю действий."""
    with app.app_context():
        before = AuditLog.query.count()
    director.post(
        "/api/restore",
        data={"file": (io.BytesIO(b'{"version":1,"products":[],"accounts":[],"orders":[],"cash_tx":[]}'), "b.json")},
        content_type="multipart/form-data",
    )
    with app.app_context():
        assert AuditLog.query.count() > before
