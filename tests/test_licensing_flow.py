"""Лицензирование в приложении: активация, триал, отсутствие сети на каждый запрос."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from conftest import make_token

from asb.licensing.machine import machine_code
from asb.services.licensing import LicenseService, binding_for_code


def _service(app):
    return app.extensions["asb_license"]


def test_machine_code_format_and_stability(app):
    service = _service(app)
    first = service.machine_code()
    assert first == service.machine_code()
    assert len(first) == 19 and first.count("-") == 3


def test_binding_is_computed_from_public_machine_code(app):
    """Продавец выпускает ключ по коду из интерфейса, не зная отпечатка."""
    code = _service(app).machine_code()
    assert binding_for_code(code) == binding_for_code(code.lower().replace("-", ""))
    assert len(binding_for_code(code)) == 8


def test_activation_with_valid_token(app, client, license_keys):
    private, _ = license_keys
    token = make_token(private, machine_hash=binding_for_code(machine_code()), days=30)

    response = client.post("/api/activate", json={"key": token})
    assert response.status_code == 200, response.get_json()
    state = _service(app).state()
    assert state["activated"] is True
    assert state["plan"] == "1 месяц"
    # активация снимает гейт: страницы открываются
    assert client.get("/login").status_code == 200


def test_activation_with_foreign_machine_is_rejected(app, client, license_keys):
    private, _ = license_keys
    other = binding_for_code("AAAA-BBBB-CCCC-DDDD")
    token = make_token(private, machine_hash=other)
    response = client.post("/api/activate", json={"key": token})
    assert response.status_code == 400
    assert _service(app).activated() is False


def test_activation_with_expired_token_is_rejected(app, client, license_keys):
    private, _ = license_keys
    from cryptography.hazmat.primitives import serialization

    from asb.licensing.tokens import issue_token

    pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    token = issue_token(
        pem,
        plan="month",
        days=1,
        machine_hash=binding_for_code(machine_code()),
        now=datetime.now() - timedelta(days=10),
    )
    response = client.post("/api/activate", json={"key": token})
    assert response.status_code == 400
    assert _service(app).activated() is False


def test_activation_with_garbage_is_rejected(client):
    for garbage in ("", "ASB1-XXXXX-XXXXX", "ILB-0000-0000", "просто текст"):
        response = client.post("/api/activate", json={"key": garbage})
        assert response.status_code == 400
        assert response.get_json()["error"]


@pytest.mark.parametrize(
    "old_key",
    [
        "ASB-MASTER-ISHIRA-LAB",
        "ILB-TRIAL-3DAYS-2026",
        "ILB-3423-9F2A-1B4C-7E8D",
        "ASB-3MONTH-2026",
    ],
)
def test_keys_of_removed_scheme_are_rejected(app, client, old_key):
    """Прежняя схема ключей удалена: мастер-пример и публичный список не активируют."""
    response = client.post("/api/activate", json={"key": old_key})
    assert response.status_code == 400
    assert response.get_json()["error"]
    assert _service(app).activated() is False


def test_old_license_file_requires_reactivation(app, client, settings):
    """Файл лицензии прежнего формата не считается действующим."""
    settings.license_file.write_text(
        '{"key": "ASB-MASTER-ISHIRA-LAB", "expires": "2099-01-01T00:00:00"}', encoding="utf-8"
    )
    assert _service(app).stored() is None
    assert _service(app).activated() is False


def test_activation_and_gate_do_not_require_network(app, client, license_keys, monkeypatch):
    """Сеть не нужна ни активации, ни проверке лицензии на обычных запросах."""
    import requests

    def explode(*args, **kwargs):  # pragma: no cover
        raise AssertionError("сетевой вызов при работе с лицензией")

    monkeypatch.setattr(requests, "get", explode)
    monkeypatch.setattr(requests, "post", explode)
    token = make_token(license_keys[0], machine_hash=binding_for_code(machine_code()), days=30)
    assert client.post("/api/activate", json={"key": token}).status_code == 200
    # гейт лицензии пройден без сети: страница ведёт на вход, а не на активацию
    page = client.get("/")
    assert page.status_code == 302
    assert "/login" in page.headers["Location"]
    assert client.get("/api/products").status_code == 401  # не авторизован, но не 402


def test_trial_allows_work_without_license(client, app):
    assert _service(app).trial().active is True
    assert client.get("/login").status_code == 200
    login = client.post(
        "/api/auth/login", json={"username": "director", "password": "director-test-password"}
    )
    assert login.status_code == 200


def test_expired_trial_and_no_license_blocks_api_and_pages(app, client, settings):
    """Просроченный триал без лицензии: API 402, страницы на /activate."""
    for path in settings.trial_paths():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            '{"start": "2020-01-01T00:00:00", "last_seen": "2020-01-01T00:00:00"}', encoding="utf-8"
        )
    assert _service(app).is_usable() is False
    response = client.get("/api/products")
    assert response.status_code == 402
    assert response.get_json() == {"error": "Пробный период истек"}
    page = client.get("/")
    assert page.status_code == 302
    assert "/activate" in page.headers["Location"]


def test_deleting_one_trial_file_does_not_extend_trial(app, settings):
    """Аудит: удаление ~/.asb_config.json сбрасывало триал."""
    service = _service(app)
    before = service.trial().days_left
    for path in settings.trial_paths():
        assert path.exists()
    settings.trial_paths()[1].unlink()
    after = LicenseService(settings).trial().days_left
    assert after <= before
    assert not settings.trial_paths()[1].exists() or after == before
