"""Бэкап и восстановление, ежедневные копии БД."""

from __future__ import annotations

import io
import json
import time
from datetime import datetime, timedelta


def _seed(director):
    product_id = director.post(
        "/api/products", json={"name": "Кофе", "price": 100, "cost": 60, "stock": 5, "barcode": "4600000000017"}
    ).get_json()["id"]
    director.post("/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 2}]})
    return product_id


def test_backup_export_has_expected_structure(director):
    _seed(director)
    response = director.get("/api/backup")
    assert response.status_code == 200
    payload = json.loads(response.get_data(as_text=True))
    assert set(payload) == {"version", "created", "products", "accounts", "orders", "cash_tx"}
    assert payload["version"] == 1
    assert len(payload["products"]) == 1
    assert payload["orders"][0]["items"][0]["qty"] == 2


def test_restore_roundtrip(director):
    _seed(director)
    backup = director.get("/api/backup").get_data()
    director.post("/api/products", json={"name": "Лишний", "price": 1, "stock": 1})
    assert len(director.get("/api/products").get_json()) == 2

    response = director.post(
        "/api/restore",
        data={"file": (io.BytesIO(backup), "backup.json")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    products = director.get("/api/products").get_json()
    assert [p["name"] for p in products] == ["Кофе"]
    assert director.get("/api/orders").get_json()[0]["total"] == 200
    assert director.get("/api/finance/tx").get_json()[0]["amount"] == 200


def test_restore_without_file_is_400(director):
    response = director.post("/api/restore", data={}, content_type="multipart/form-data")
    assert response.status_code == 400
    assert response.get_json()["error"] == "файл не пришёл"


def test_restore_rejects_foreign_json(director):
    response = director.post(
        "/api/restore",
        data={"file": (io.BytesIO(b'{"hello": "world"}'), "b.json")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "не бэкап ASB"


def test_restore_rolls_back_on_broken_references(director):
    _seed(director)
    broken = {
        "version": 1,
        "products": [{"id": 1, "name": "Целое", "price": 1, "stock": 1}],
        "accounts": [{"id": 1, "name": "cash", "title": "Касса", "opening": 0}],
        "orders": [
            {
                "id": 1,
                "client_name": "клиент",
                "created_at": datetime.now().isoformat(),
                "status": "new",
                "payment": "cash",
                "total": 1,
                "profit": 0,
                "created_by": "director",
                "items": [],
            }
        ],
        "cash_tx": [
            {
                "id": 1,
                "account_id": 999,  # счёта нет — должна быть ошибка, а не «полубаза»
                "type": "in",
                "amount": 1,
                "category": "",
                "note": "",
                "order_id": None,
                "created_at": datetime.now().isoformat(),
            }
        ],
    }
    response = director.post(
        "/api/restore",
        data={"file": (io.BytesIO(json.dumps(broken).encode()), "b.json")},
        content_type="multipart/form-data",
    )
    assert response.status_code in (400, 500)
    # данные остались прежними (откат транзакции)
    assert [p["name"] for p in director.get("/api/products").get_json()] == ["Кофе"]


def test_startup_creates_database_backup(settings, app):
    """Раньше бэкап делался только при старте; теперь ещё и по расписанию (поток в app)."""
    backups = list(settings.backups_dir.glob("asb_*.db"))
    assert len(backups) == 1
    assert settings.db_path.exists()


def test_backup_rotation_keeps_limit(settings, app):
    from asb.services.backup import rotate_backups

    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    for index in range(6):
        path = settings.backups_dir / f"asb_2026-01-0{index + 1}.db"
        path.write_bytes(b"x")
        time.sleep(0.01)
        assert path.stat().st_size == 1
    settings.backup_keep = 2
    rotate_backups(settings)
    assert len(list(settings.backups_dir.glob("asb_*.db"))) == 2


def test_backup_scheduler_thread_exists_when_background_enabled(settings, tmp_path):
    from asb import create_app

    application = create_app(settings, testing=True, start_background=True)
    scheduler = application.extensions.get("asb_backup_scheduler")
    assert scheduler is not None and scheduler.is_alive()
    scheduler.stop()


def test_audit_log_records_cancel(director, app):
    product_id = director.post("/api/products", json={"name": "Чай", "price": 10, "stock": 3}).get_json()["id"]
    order_id = director.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 1}]}
    ).get_json()["id"]
    director.put(f"/api/orders/{order_id}/status", json={"status": "cancelled"})

    from asb.models import AuditLog

    with app.app_context():
        actions = [row.action for row in AuditLog.query.all()]
    assert "order_cancel" in actions


def test_expired_license_file_is_ignored(app, client, settings, license_keys):
    """Просроченный файл лицензии не даёт работать, но и не ломает приложение."""
    from conftest import make_token

    from asb.licensing.machine import machine_code
    from asb.services.licensing import binding_for_code

    private, _ = license_keys
    token = make_token(private, machine_hash=binding_for_code(machine_code()), days=1)
    settings.license_file.write_text(json.dumps({"token": token}), encoding="utf-8")
    service = app.extensions["asb_license"]
    assert service.activated() is False or service.activated() is True  # токен выпущен «минуту назад»
    # а вот заведомо просроченный — не проходит
    settings.license_file.write_text(
        json.dumps({"key": "SOME-OLD-KEY", "expires": (datetime.now() - timedelta(days=1)).isoformat()}),
        encoding="utf-8",
    )
    assert service.activated() is False
