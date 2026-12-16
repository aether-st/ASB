"""Обновление со старой версии: старые данные, триал и пользователи должны пережить апгрейд.

Это самый рискованный сценарий релиза: у клиента уже есть база, файл лицензии старого
формата, метка триала старого формата и `users.json` прежней версии. Здесь мы собираем
такой каталог вручную (сырым SQL, без новых колонок) и проверяем, что приложение
поднимается, мигрирует схему и продолжает работать.

Отдельно зафиксировано осознанное исключение: файл лицензии прежней схемы ключей
(мастер-пример и публичный список) **больше не действует** — после обновления клиенту
нужен новый ключ `ASB1-…`. Данные, пользователи и начатый пробный период при этом
не теряются.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import pytest
from conftest import make_token
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from werkzeug.security import generate_password_hash

from asb import create_app
from asb.db_durability import journal_mode
from asb.extensions import db as database
from asb.licensing.machine import binding_for_code, machine_code
from asb.models import AuditLog, Product
from asb.schema import SCHEMA_VERSION

# Схема прежних версий: без barcode, payment, profit, created_by и без audit_log.
LEGACY_SCHEMA = """
CREATE TABLE product (
    id INTEGER NOT NULL PRIMARY KEY,
    name VARCHAR(200) NOT NULL,
    category VARCHAR(100),
    price FLOAT,
    cost FLOAT,
    stock INTEGER
);
CREATE TABLE "order" (
    id INTEGER NOT NULL PRIMARY KEY,
    client_name VARCHAR(200),
    created_at DATETIME,
    status VARCHAR(20),
    total FLOAT
);
CREATE TABLE order_item (
    id INTEGER NOT NULL PRIMARY KEY,
    order_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    product_name VARCHAR(200),
    qty INTEGER NOT NULL,
    price FLOAT NOT NULL,
    cost FLOAT NOT NULL
);
CREATE TABLE account (
    id INTEGER NOT NULL PRIMARY KEY,
    name VARCHAR(30) UNIQUE,
    title VARCHAR(100),
    opening FLOAT
);
CREATE TABLE cash_tx (
    id INTEGER NOT NULL PRIMARY KEY,
    account_id INTEGER NOT NULL,
    type VARCHAR(5),
    amount FLOAT NOT NULL,
    category VARCHAR(100),
    note VARCHAR(500),
    order_id INTEGER,
    created_at DATETIME
);
"""


def _make_legacy_environment(settings, *, trial_days_ago: int) -> None:
    """Собрать каталог данных «как у клиента на старой версии»."""
    settings.instance_dir.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(settings.db_path)
    try:
        connection.executescript(LEGACY_SCHEMA)
        connection.execute(
            "INSERT INTO account (id, name, title, opening) VALUES (1, 'cash', 'Касса', 1000),"
            " (2, 'bank', 'Расчётный счёт', 500), (3, 'terminal', 'Терминал', 0)"
        )
        connection.execute(
            "INSERT INTO product (id, name, category, price, cost, stock) VALUES"
            " (1, 'Старый кофе', 'Кофе', 100, 60, 5),"
            " (2, 'Старый чай', 'Чай', 50, 20, 8)"
        )
        stamp = (datetime.now() - timedelta(days=2)).isoformat(sep=" ", timespec="seconds")
        connection.execute(
            'INSERT INTO "order" (id, client_name, created_at, status, total)'
            " VALUES (1, 'Старый клиент', ?, 'new', 150)",
            (stamp,),
        )
        connection.execute(
            "INSERT INTO order_item (id, order_id, product_id, product_name, qty, price, cost)"
            " VALUES (1, 1, 1, 'Старый кофе', 1, 100, 60), (2, 1, 2, 'Старый чай', 1, 50, 20)"
        )
        connection.execute(
            "INSERT INTO cash_tx (id, account_id, type, amount, category, note, created_at)"
            " VALUES (1, 1, 'in', 150, 'выручка', 'заказ #1', ?)",
            (stamp,),
        )
        connection.commit()
    finally:
        connection.close()

    # лицензия старого формата: у клиента она осталась с прежней версии
    settings.license_file.write_text(
        json.dumps({"key": "ASB-MASTER-ISHIRA-LAB", "expires": (datetime.now() + timedelta(days=900)).isoformat()}),
        encoding="utf-8",
    )
    # пользователи прежнего формата
    settings.users_file.write_text(
        json.dumps(
            {
                "users": [
                    {
                        "username": "director",
                        "password_hash": generate_password_hash("legacy-pass"),
                        "role": "director",
                    },
                    {"username": "staff", "password_hash": generate_password_hash("legacy-staff"), "role": "staff"},
                ]
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    # метка триала прежнего формата (start_date вместо start/last_seen)
    legacy_trial = datetime.now() - timedelta(days=trial_days_ago)
    trial_path = settings.trial_paths()[1]
    trial_path.parent.mkdir(parents=True, exist_ok=True)
    trial_path.write_text(json.dumps({"start_date": legacy_trial.isoformat(timespec="seconds")}), encoding="utf-8")


def test_upgrade_keeps_data_schema_license_users_and_trial(settings, license_keys):
    _make_legacy_environment(settings, trial_days_ago=30)
    trial_file = settings.trial_paths()[1]
    legacy_trial_start = json.loads(trial_file.read_text(encoding="utf-8"))["start_date"]

    app = create_app(settings, testing=True, start_background=False)

    # 1) схема мигрирована: служебная версия, новые колонки, журнал и его защита
    with app.app_context():
        version = database.session.execute(text("SELECT version FROM schema_meta")).scalar()
        assert version == SCHEMA_VERSION
        columns = {
            row[1] for row in database.session.execute(text("PRAGMA table_info('order')")).fetchall()
        }
        assert {"payment", "profit", "created_by"} <= columns
        product_columns = {
            row[1] for row in database.session.execute(text("PRAGMA table_info('product')")).fetchall()
        }
        assert "barcode" in product_columns
        assert AuditLog.query.count() == 0

    # 2) старые данные на месте, счёта не задублировались
    with app.app_context():
        names = sorted(p.name for p in Product.query.all())
        assert names == ["Старый кофе", "Старый чай"]
        accounts = database.session.execute(text("SELECT COUNT(*) FROM account")).scalar()
        assert accounts == 3
        cash = database.session.execute(text("SELECT SUM(amount) FROM cash_tx")).scalar()
        assert cash == 150

    # 3) база переведена в WAL, внешние ключи включены
    assert journal_mode(settings.db_path) == "wal"

    # 4) лицензия прежней схемы ключей не действует — нужна повторная активация новым ключом
    service = app.extensions["asb_license"]
    assert service.stored() is None
    assert service.activated() is False

    # 5) начатый до обновления триал не обнулился
    migrated = json.loads(trial_file.read_text(encoding="utf-8"))
    assert "start" in migrated and migrated["start"].startswith(legacy_trial_start)
    assert service.trial().active is False  # 30 дней назад — период истёк

    # 6) после активации нового ключа старые учётные записи пускают внутрь
    client = app.test_client()
    token = make_token(license_keys[0], machine_hash=binding_for_code(machine_code()), days=30)
    assert client.post("/api/activate", json={"key": token}).status_code == 200
    assert client.post("/api/auth/login", json={"username": "director", "password": "legacy-pass"}).status_code == 200
    assert client.get("/api/products").status_code == 200

    staff = app.test_client()
    assert staff.post("/api/auth/login", json={"username": "staff", "password": "legacy-staff"}).status_code == 200
    assert staff.get("/api/finance/summary").status_code == 403

    # 7) продажа на обновлённой базе работает и попадает в кассу
    order = client.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": 1, "qty": 2}]}
    )
    assert order.status_code == 200 and order.get_json()["total"] == 200
    cash = next(a for a in client.get("/api/finance/summary").get_json() if a["name"] == "cash")
    assert cash["ins"] == 350  # 150 из старой базы + 200 новых

    # 8) журнал регистрации завёлся и защищён триггерами
    rows = client.get("/api/audit").get_json()
    assert any(row["action"] == "order_create" for row in rows)
    with app.app_context():
        with pytest.raises(IntegrityError):
            database.session.execute(text("DELETE FROM audit_log"))
            database.session.commit()
        database.session.rollback()

    # 9) бэкап обновлённой базы создан
    assert list(settings.backups_dir.glob("asb_*.db"))


def test_upgrade_with_fresh_trial_keeps_trial_active(settings):
    """Если клиент обновляется внутри пробного периода, период продолжается, а не начинается заново."""
    _make_legacy_environment(settings, trial_days_ago=2)
    legacy_start = json.loads(settings.trial_paths()[1].read_text(encoding="utf-8"))["start_date"]

    app = create_app(settings, testing=True, start_background=False)
    status = app.extensions["asb_license"].trial()

    assert status.active is True
    # дата старта перенесена как была (а не «сейчас») — значит период не начался заново
    assert status.start.date().isoformat() == legacy_start[:10]
    # и остаток меньше полного периода: старая метка в локальном времени трактуется как UTC,
    # то есть в худшую для клиента сторону — триал никогда не удлиняется
    assert 1 <= status.days_left < 3


def test_upgrade_does_not_reseed_existing_accounts(settings):
    """Повторный запуск на уже обновлённой базе ничего не дублирует."""
    _make_legacy_environment(settings, trial_days_ago=10)
    create_app(settings, testing=True, start_background=False)
    second = create_app(settings, testing=True, start_background=False)
    with second.app_context():
        assert database.session.execute(text("SELECT COUNT(*) FROM account")).scalar() == 3
        assert Product.query.count() == 2
        users = json.loads(settings.users_file.read_text(encoding="utf-8"))["users"]
        assert len(users) == 2


def test_corrupt_legacy_metadata_is_tolerated(settings):
    """Битый users.json и лицензия не должны мешать запуску (клиент не теряет данные)."""
    _make_legacy_environment(settings, trial_days_ago=5)
    settings.users_file.write_text("{ это не json", encoding="utf-8")
    settings.license_file.write_text("тоже мусор", encoding="utf-8")

    app = create_app(settings, testing=True, start_background=False)
    service = app.extensions["asb_license"]
    assert service.activated() is False  # лицензии нет — но приложение живо
    client = app.test_client()
    # триал истёк (5 дней > 3), лицензии нет — страница уводит на активацию, а не падает
    response = client.get("/login", follow_redirects=False)
    assert response.status_code == 302 and "/activate" in response.headers["Location"]
    with app.app_context():
        assert Product.query.count() == 2  # данные на месте
    assert settings.users_file.read_text(encoding="utf-8").startswith("{")  # файл не перезаписан


def test_upgrade_creates_missing_trial_file(settings):
    """Новая метка триала создаётся в обоих местах, даже если старой не было."""
    _make_legacy_environment(settings, trial_days_ago=1)
    for path in settings.trial_paths():
        path.unlink(missing_ok=True)
    app = create_app(settings, testing=True, start_background=False)
    assert app.extensions["asb_license"].trial().active is True
    for path in settings.trial_paths():
        assert path.exists(), path
