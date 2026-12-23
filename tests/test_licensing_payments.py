"""Оплата лицензии: счёт ЮKassa, метаданные для выдачи ключа, выдача ключа экрану.

Ключевая проверка — в ``metadata`` платежа уходит код компьютера: именно по нему
сервис выдачи выпускает ключ сразу после оплаты. Раньше этих данных не было, и
ключ приходилось выдавать вручную, переписываясь с покупателем.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from conftest import make_token
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from asb.blueprints.licensing import TARIFFS, _machine_code_from, _platform_fee
from asb.licensing.machine import binding_for_code, machine_code
from asb.licensing.tokens import LicenseError, issue_token, verify_token

MACHINE = "ABCD-EFGH-JKLM-NPQR"
FOREIGN_MACHINE = "ZZZZ-YYYY-XXXX-WWWW"
YOOKASSA_OK = {
    "id": "payment-1",
    "status": "pending",
    "confirmation": {"confirmation_url": "https://yookassa.test/confirm/1"},
}


class FakeResponse:
    """Ответ HTTP-клиента для monkeypatch."""

    def __init__(self, status_code: int = 200, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict:
        return self._payload


def _private_pem(private: Ed25519PrivateKey) -> str:
    """Приватный ключ Ed25519 в PEM — в таком виде его принимает issue_token."""
    return private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")


@pytest.fixture()
def payments_enabled(app):
    """Включить ЮKassa и сервис выдачи в настройках приложения."""
    config = app.config["ASB_SETTINGS"]
    config.yookassa_shop_id = "test-shop"
    config.yookassa_secret_key = "test-secret"
    config.license_service_url = "https://license.test"
    config.payment_return_url = ""
    config.platform_fee_percent = 0.0
    return config


def test_pay_without_credentials_is_503(client):
    """Без ключей ЮKassa приложение честно отвечает «не настроено»."""
    response = client.post("/api/pay", json={"tariff": "month", "machine_code": MACHINE})
    assert response.status_code == 503
    assert "ЮKassa" in response.get_json()["error"]


def test_pay_sends_machine_code_for_automatic_key_issue(client, payments_enabled, monkeypatch):
    """Платёж несёт тариф, код компьютера и привязку — ключ выпустится сам."""
    sent: dict = {}

    def fake_post(url, **kwargs):
        sent["url"] = url
        sent.update(kwargs)
        return FakeResponse(200, YOOKASSA_OK)

    monkeypatch.setattr("asb.blueprints.licensing.requests.post", fake_post)
    response = client.post(
        "/api/pay", json={"tariff": "3month", "machine_code": MACHINE, "order_id": "17"}
    )
    assert response.status_code == 200, response.get_json()
    data = response.get_json()
    assert data["payment_url"] == "https://yookassa.test/confirm/1"
    assert data["amount"] == "1299.00"
    assert data["machine_code"] == MACHINE
    assert data["order_id"] == "17"

    metadata = sent["json"]["metadata"]
    assert metadata["tariff"] == "3month"
    assert metadata["machine_code"] == MACHINE
    assert metadata["binding"] == binding_for_code(MACHINE).hex()
    assert metadata["order_id"] == "17"
    assert sent["json"]["amount"]["value"] == "1299.00"
    assert sent["json"]["confirmation"]["type"] == "redirect"


def test_pay_without_machine_code_binds_to_this_computer(client, payments_enabled, monkeypatch):
    """Клиент без кода в запросе: ключ привяжется к компьютеру, где идёт оплата."""
    sent: dict = {}

    def fake_post(url, **kwargs):
        sent.update(kwargs)
        return FakeResponse(200, YOOKASSA_OK)

    monkeypatch.setattr("asb.blueprints.licensing.requests.post", fake_post)
    response = client.post("/api/pay", json={"tariff": "month"})
    assert response.status_code == 200
    assert sent["json"]["metadata"]["machine_code"] == machine_code()


@pytest.mark.parametrize("broken", ["ABC", "IIII-IIII-IIII-IIII", "1234", "ABCD-EFGH-JKLM-NPQ"])
def test_pay_rejects_broken_machine_code(client, payments_enabled, broken):
    """Некорректный код компьютера не превращается в счёт на неверный ключ."""
    response = client.post("/api/pay", json={"tariff": "month", "machine_code": broken})
    assert response.status_code == 400, broken
    assert "компьютера" in response.get_json()["error"]


def test_platform_fee_is_added_only_when_configured(client, payments_enabled, monkeypatch):
    """Комиссия площадки добавляется к сумме тарифа, если задана."""
    payments_enabled.platform_fee_percent = 7.0
    sent: dict = {}

    def fake_post(url, **kwargs):
        sent.update(kwargs)
        return FakeResponse(200, YOOKASSA_OK)

    monkeypatch.setattr("asb.blueprints.licensing.requests.post", fake_post)
    response = client.post("/api/pay", json={"tariff": "month", "machine_code": MACHINE})
    assert response.get_json()["amount"] == "533.93"
    assert sent["json"]["amount"]["value"] == "533.93"


def test_platform_fee_helper():
    """Комиссия считается от тарифа и не меняет сумму при нуле."""
    assert _platform_fee("499.00", 0) == "499.00"
    assert _platform_fee("499.00", 7) == "533.93"
    assert _platform_fee("4499.00", 3.5) == "4656.47"


def test_payment_return_url_is_used(client, payments_enabled, monkeypatch):
    """Продавец может вернуть покупателя на страницу с ключом."""
    payments_enabled.payment_return_url = "https://aetherst.ru/asb/thanks.html?order={order_id}"
    sent: dict = {}

    def fake_post(url, **kwargs):
        sent.update(kwargs)
        return FakeResponse(200, YOOKASSA_OK)

    monkeypatch.setattr("asb.blueprints.licensing.requests.post", fake_post)
    client.post("/api/pay", json={"tariff": "month", "machine_code": MACHINE})
    assert sent["json"]["confirmation"]["return_url"] == payments_enabled.payment_return_url


def test_order_status_returns_key_bound_to_this_computer(client, payments_enabled, license_keys, monkeypatch):
    """Экран активации забирает ключ у сервиса выдачи и проверяет привязку."""
    private, _public_hex = license_keys
    token = make_token(private, machine_hash=binding_for_code(machine_code()), days=30)
    monkeypatch.setattr(
        "asb.blueprints.licensing.requests.get",
        lambda url, **kwargs: FakeResponse(200, {"order_id": 17, "status": "issued", "key": token}),
    )
    response = client.get("/api/order/status?order_id=17")
    assert response.status_code == 200, response.get_json()
    data = response.get_json()
    assert data["key"] == token
    assert data["plan"] == "1 месяц"
    assert data["expires"]


def test_order_status_pending_before_key_is_issued(client, payments_enabled, monkeypatch):
    """Пока ключ не выпущен, приложение просит подождать, а не показывает ошибку."""
    monkeypatch.setattr(
        "asb.blueprints.licensing.requests.get",
        lambda url, **kwargs: FakeResponse(200, {"order_id": 17, "status": "pending"}),
    )
    response = client.get("/api/order/status?order_id=17")
    assert response.status_code == 200
    assert response.get_json()["pending"] is True


def test_order_status_rejects_key_of_another_computer(client, payments_enabled, license_keys, monkeypatch):
    """Ключ, выпущенный для другого компьютера, экрану активации не отдаётся."""
    private, _public_hex = license_keys
    foreign = issue_token(
        _private_pem(private),
        plan=1,
        days=30,
        machine_hash=binding_for_code(FOREIGN_MACHINE),
        serial=99,
    )
    monkeypatch.setattr(
        "asb.blueprints.licensing.requests.get",
        lambda url, **kwargs: FakeResponse(200, {"order_id": 17, "key": foreign}),
    )
    response = client.get("/api/order/status?order_id=17")
    assert response.status_code == 409
    assert "другого компьютера" in response.get_json()["error"]


def test_order_status_requires_service_and_order(client, app):
    """Без адреса сервиса выдачи и без номера заказа — понятные отказы, не 500."""
    assert client.get("/api/order/status").status_code == 503
    app.config["ASB_SETTINGS"].license_service_url = "https://license.test"
    assert client.get("/api/order/status").status_code == 400
    assert client.get("/api/order/status?order_id=abc").status_code == 400


def test_order_status_handles_service_failure(client, payments_enabled, monkeypatch):
    """Сбой сервиса выдачи не роняет экран активации."""

    def boom(url, **kwargs):
        raise OSError("network down")

    monkeypatch.setattr("asb.blueprints.licensing.requests.get", boom)
    assert client.get("/api/order/status?order_id=17").status_code == 502

    monkeypatch.setattr(
        "asb.blueprints.licensing.requests.get",
        lambda url, **kwargs: FakeResponse(404, {"error": "нет заказа"}),
    )
    assert client.get("/api/order/status?order_id=17").status_code == 404


def test_machine_code_from_request_normalizes_and_validates():
    """Код компьютера из запроса приводится к канону и проверяется."""
    assert _machine_code_from({"machine_code": "abcd-efgh-jklm-npqr"}) == MACHINE
    assert _machine_code_from({"machine_code": "ABCDEFGHJKLMNPQR"}) == MACHINE
    for broken in ("ABCD-EFGH-IJKL-MNOP", "ABCD-EFGH-JKLM-NPQ", "ABC"):
        with pytest.raises(LicenseError):
            _machine_code_from({"machine_code": broken})


def test_issued_key_verifies_with_app_verifier(license_keys):
    """Ключ, выпущенный по коду из запроса, принимается верификатором приложения."""
    private, public_hex = license_keys
    token = issue_token(
        _private_pem(private),
        plan=3,
        days=90,
        machine_hash=binding_for_code(MACHINE),
        serial=5,
    )
    verified = verify_token(token, {1: public_hex}, machine_hash=binding_for_code(MACHINE))
    assert verified.plan == 3
    assert verified.bound_to_machine is True
    assert verified.expires > datetime.now().timestamp()
    assert verified.serial == 5
    assert verified.plan_name == "3 месяца"


def test_tariff_codes_and_amounts_are_stable():
    """Тарифы приложения совпадают с прайс-листом (код и сумма)."""
    assert TARIFFS == {
        "month": "499.00",
        "3month": "1299.00",
        "6month": "2399.00",
        "year": "4499.00",
    }
