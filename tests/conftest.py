"""Общие фикстуры тестов ASB.

Каждый тест получает полностью изолированную среду: свою папку данных, свою БД,
свой HOME (чтобы триал не трогал файлы разработчика), свой ключ лицензии Ed25519
и выключенные фоновые потоки.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from asb import create_app
from asb.config import load_settings

DIRECTOR_PASSWORD = "director-test-password"
STAFF_PASSWORD = "staff-test-password"


@pytest.fixture()
def license_keys() -> tuple[Ed25519PrivateKey, str]:
    """Тестовая пара ключей лицензии: (приватный ключ, hex публичного)."""
    private = Ed25519PrivateKey.generate()
    public_hex = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    ).hex()
    return private, public_hex


@pytest.fixture()
def settings(tmp_path, monkeypatch, license_keys):
    """Настройки с изолированными путями и тестовым публичным ключом лицензии."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret-key-" + "0" * 40)
    monkeypatch.setenv("LICENSE_SECRET_SALT", "test-salt")
    monkeypatch.setenv("DIRECTOR_PASSWORD", DIRECTOR_PASSWORD)
    monkeypatch.setenv("STAFF_PASSWORD", STAFF_PASSWORD)
    monkeypatch.setenv("ASB_LICENSE_PUBKEYS", f"1:{license_keys[1]}")
    monkeypatch.setenv("ASB_LEGACY_KEYS", "1")
    monkeypatch.setenv("ASB_TRIAL_DAYS", "3")
    monkeypatch.setenv("ASB_BACKUP_INTERVAL_HOURS", "24")
    return load_settings(base_dir=tmp_path, env_file=tmp_path / ".env", persist=False)


@pytest.fixture()
def app(settings):
    application = create_app(settings, testing=True, start_background=False)
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def director(client):
    """Клиент, вошедший директором (пробный период активен)."""
    response = client.post("/api/auth/login", json={"username": "director", "password": DIRECTOR_PASSWORD})
    assert response.status_code == 200, response.get_json()
    return client


@pytest.fixture()
def staff(app):
    """Отдельный клиент, вошедший продавцом."""
    client = app.test_client()
    response = client.post("/api/auth/login", json={"username": "staff", "password": STAFF_PASSWORD})
    assert response.status_code == 200, response.get_json()
    return client


def make_token(private: Ed25519PrivateKey, *, machine_hash: bytes, days: int = 30,
               plan: int | str = 1, key_id: int = 1, serial: int = 1) -> str:
    """Выпустить токен лицензии тестовым ключом."""
    from asb.licensing.tokens import issue_token

    pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return issue_token(
        pem,
        plan=plan,
        days=days,
        key_id=key_id,
        machine_hash=machine_hash,
        serial=serial,
        now=datetime.now() - timedelta(minutes=1),
    )


def example_product(client, **overrides) -> int:
    """Создать товар директором и вернуть его id."""
    payload = {"name": "Тестовый товар", "price": 100, "cost": 60, "stock": 10}
    payload.update(overrides)
    response = client.post("/api/products", json=payload)
    assert response.status_code == 200, response.get_json()
    return response.get_json()["id"]
