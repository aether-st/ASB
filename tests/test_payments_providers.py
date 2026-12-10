"""Профили касс: АТОЛ Онлайн и ЮKassa — тела запросов, авторизация, разбор ответов.

HTTP не вызывается по-настоящему: подменяем requests, а проверяем ровно то, что уйдёт кассе.
Так маппинг полей виден в диффе и не может «поехать» незаметно.
"""

from __future__ import annotations

import json

import pytest
import requests

from asb.services import payments as payments_service
from asb.services.payment_settings import PaymentSettings
from asb.services.payments import AtolOnlineProvider, YooKassaProvider, get_provider


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload) if payload is not None else "")

    @property
    def content(self) -> bytes:
        return self.text.encode()

    def json(self):
        if self._payload is None:
            raise ValueError("не json")
        return self._payload


def _atol_config(**overrides) -> PaymentSettings:
    base = {
        "payment_mode": "cloud_kkt",
        "kkt_provider": "atol",
        "kkt_group": "he1t2y3",
        "kkt_token": "atol-token",
        "kkt_client_contact": "check@example.ru",
        "org_name": "ИП Иванов",
        "org_inn": "770123456789",
        "org_address": "Москва, ул. Тестовая, 1",
        "tax_system": "usn_income",
        "vat_default": "none",
    }
    base.update(overrides)
    return PaymentSettings(**base)


def _yookassa_config(**overrides) -> PaymentSettings:
    base = {
        "payment_mode": "cloud_kkt",
        "kkt_provider": "yookassa",
        "kkt_shop_id": "123456",
        "kkt_secret_key": "live_secret",
        "kkt_client_contact": "+79001234567",
        "org_name": "ИП Иванов",
        "org_inn": "770123456789",
        "tax_system": "usn_income",
        "vat_default": "20",
    }
    base.update(overrides)
    return PaymentSettings(**base)


RECEIPT = {
    "order_id": 42,
    "client": "Покупатель",
    "total": 290.0,
    "payment_type": "cash",
    "tax_system": "usn_income",
    "items": [
        {
            "name": "Капучино",
            "quantity": 2,
            "price": 145.0,
            "sum": 290.0,
            "vat": "20",
            "payment_method": "full_payment",
            "payment_subject": "commodity",
        }
    ],
}


def test_default_provider_is_atol():
    """По умолчанию предлагаем АТОЛ Онлайн — самый частый выбор у малого бизнеса."""
    assert PaymentSettings().kkt_provider == "atol"


def test_provider_is_chosen_from_settings():
    assert isinstance(get_provider(_atol_config()), AtolOnlineProvider)
    assert isinstance(get_provider(_yookassa_config()), YooKassaProvider)
    assert get_provider(PaymentSettings(payment_mode="offline")).name == "offline"


def test_atol_payload_matches_api_shape():
    payload = AtolOnlineProvider(_atol_config()).build_payload(RECEIPT)
    receipt = payload["receipt"]
    assert payload["external_id"].startswith("asb-42-")
    assert receipt["company"] == {
        "sno": "usn",
        "inn": "770123456789",
        "payment_address": "Москва, ул. Тестовая, 1",
    }
    assert receipt["client"] == {"email": "check@example.ru"}
    assert receipt["items"][0] == {
        "name": "Капучино",
        "price": 145.0,
        "quantity": 2.0,
        "sum": 290.0,
        "payment_method": "full_payment",
        "payment_object": "commodity",
        "vat": {"type": "vat20"},
    }
    assert receipt["payments"] == [{"type": "cash", "sum": 290.0}]
    assert receipt["total"] == 290.0
    assert "timestamp" in payload


@pytest.mark.parametrize(
    "order_payment,expected",
    (("cash", "cash"), ("terminal", "electronically"), ("bank", "electronically")),
)
def test_atol_payment_type_mapping(order_payment, expected):
    payload = AtolOnlineProvider(_atol_config()).build_payload({**RECEIPT, "payment_type": order_payment})
    assert payload["receipt"]["payments"][0]["type"] == expected


@pytest.mark.parametrize(
    "tax,expected",
    (("osn", "osn"), ("usn_income", "usn"), ("usn_income_expense", "usn2"), ("patent", "patent")),
)
def test_atol_tax_system_mapping(tax, expected):
    payload = AtolOnlineProvider(_atol_config(tax_system=tax)).build_payload(RECEIPT)
    assert payload["receipt"]["company"]["sno"] == expected


@pytest.mark.parametrize("vat,expected", (("none", "none"), ("0", "vat0"), ("10", "vat10"), ("20", "vat20")))
def test_atol_vat_mapping(vat, expected):
    receipt = {**RECEIPT, "items": [{**RECEIPT["items"][0], "vat": vat}]}
    payload = AtolOnlineProvider(_atol_config()).build_payload(receipt)
    assert payload["receipt"]["items"][0]["vat"]["type"] == expected


def test_atol_send_uses_group_url_and_token(monkeypatch):
    captured = {}

    def fake_post(url, json=None, headers=None, **kwargs):
        captured.update({"url": url, "body": json, "headers": headers})
        return FakeResponse(200, {"uuid": "abc-1", "status": "done", "payload": {"fiscal_document_number": "998877"}})

    monkeypatch.setattr(payments_service.requests, "post", fake_post)
    result = AtolOnlineProvider(_atol_config()).send(RECEIPT)
    assert captured["url"] == "https://online.atol.ru/possystem/v4/he1t2y3/sell"
    assert captured["headers"]["Token"] == "atol-token"
    assert result.ok and result.fiscal_sign == "998877" and result.provider_receipt_id == "abc-1"


def test_atol_wait_status_is_accepted_as_pending(monkeypatch):
    monkeypatch.setattr(
        payments_service.requests, "post", lambda *a, **k: FakeResponse(200, {"uuid": "u-1", "status": "wait"})
    )
    result = AtolOnlineProvider(_atol_config()).send(RECEIPT)
    assert result.ok is True and result.pending is True
    assert result.provider_receipt_id == "u-1"


def test_atol_fail_status_gives_readable_error(monkeypatch):
    monkeypatch.setattr(
        payments_service.requests,
        "post",
        lambda *a, **k: FakeResponse(200, {"status": "fail", "error": {"text": "Неверный код группы"}}),
    )
    result = AtolOnlineProvider(_atol_config()).send(RECEIPT)
    assert result.ok is False and "код группы" in result.error


def test_atol_check_explains_missing_fields():
    ok, message = AtolOnlineProvider(_atol_config(kkt_group="")).check()
    assert ok is False and "группы" in message
    ok, message = AtolOnlineProvider(_atol_config(kkt_client_contact="")).check()
    assert ok is False and "контакт" in message
    ok, message = AtolOnlineProvider(_atol_config(org_inn="")).check()
    assert ok is False and "ИНН" in message


def test_atol_check_reports_unreachable_service(monkeypatch):
    def boom(*args, **kwargs):
        raise requests.ConnectionError("нет сети")

    monkeypatch.setattr(payments_service.requests, "get", boom)
    ok, message = AtolOnlineProvider(_atol_config()).check()
    assert ok is False and "не отвечает" in message.lower()


def test_yookassa_payload_matches_api_shape():
    payload = YooKassaProvider(_yookassa_config()).build_payload(RECEIPT)
    assert payload["type"] == "payment"
    assert payload["send"] is True
    assert payload["customer"] == {"phone": "+79001234567"}
    assert payload["items"][0] == {
        "description": "Капучино",
        "quantity": "2.00",
        "amount": {"value": "145.00", "currency": "RUB"},
        "vat_code": 4,  # 20%
        "payment_subject": "commodity",
        "payment_mode": "full_payment",
    }
    assert payload["settlements"][0]["amount"] == {"value": "290.00", "currency": "RUB"}


@pytest.mark.parametrize("vat,code", (("none", 1), ("0", 2), ("10", 3), ("20", 4), ("5", 7), ("7", 8)))
def test_yookassa_vat_code_mapping(vat, code):
    receipt = {**RECEIPT, "items": [{**RECEIPT["items"][0], "vat": vat}]}
    payload = YooKassaProvider(_yookassa_config()).build_payload(receipt)
    assert payload["items"][0]["vat_code"] == code


def test_yookassa_send_uses_basic_auth_and_idempotence_key(monkeypatch):
    captured = {}

    def fake_post(url, json=None, auth=None, headers=None, **kwargs):
        captured.update({"url": url, "body": json, "auth": auth, "headers": headers})
        return FakeResponse(200, {"id": "rec-1", "status": "succeeded", "fiscal_document_number": "556677"})

    monkeypatch.setattr(payments_service.requests, "post", fake_post)
    result = YooKassaProvider(_yookassa_config()).send(RECEIPT)
    assert captured["url"] == "https://api.yookassa.ru/v3/receipts"
    assert captured["auth"] == ("123456", "live_secret")
    assert captured["headers"]["Idempotence-Key"].startswith("asb-")
    assert result.ok and result.fiscal_sign == "556677" and result.provider_receipt_id == "rec-1"


def test_yookassa_pending_and_canceled_statuses(monkeypatch):
    monkeypatch.setattr(
        payments_service.requests, "post", lambda *a, **k: FakeResponse(200, {"id": "r", "status": "pending"})
    )
    assert YooKassaProvider(_yookassa_config()).send(RECEIPT).pending is True

    monkeypatch.setattr(
        payments_service.requests, "post", lambda *a, **k: FakeResponse(200, {"id": "r", "status": "canceled"})
    )
    result = YooKassaProvider(_yookassa_config()).send(RECEIPT)
    assert result.ok is False and "отменила" in result.error


def test_yookassa_check_reports_auth_problem(monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(401, {"error": "unauthorized"}))
    ok, message = YooKassaProvider(_yookassa_config()).check()
    assert ok is False and "shop_id" in message


def test_yookassa_check_reports_shop(monkeypatch):
    monkeypatch.setattr(
        payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"account_id": "123456"})
    )
    ok, message = YooKassaProvider(_yookassa_config()).check()
    assert ok is True and "123456" in message


def test_yookassa_check_requires_contact(monkeypatch):
    ok, message = YooKassaProvider(_yookassa_config(kkt_client_contact="")).check()
    assert ok is False and "контакт" in message


def test_profile_fields_define_readiness():
    """У каждой кассы свои обязательные поля: АТОЛ — группа и токен, ЮKassa — shop_id и ключ."""
    assert _atol_config().receipt_ready is True
    assert _atol_config(kkt_group="").receipt_ready is False
    assert _yookassa_config().receipt_ready is True
    assert _yookassa_config(kkt_secret_key="").receipt_ready is False
    assert _yookassa_config(kkt_group="что-то лишнее").receipt_ready is True  # лишнее не мешает


def test_settings_save_and_reload_provider_fields(director, monkeypatch):
    """Настройки профиля сохраняются в .env и читаются обратно, секреты маскируются."""
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"account_id": "9"}))
    response = director.put(
        "/api/settings/payments",
        json={
            "payment_mode": "cloud_kkt",
            "kkt_provider": "yookassa",
            "kkt_shop_id": "123456",
            "kkt_secret_key": "live_secret_key",
            "kkt_client_contact": "check@example.ru",
            "org_name": "ИП Иванов",
            "org_inn": "770123456789",
            "tax_system": "usn_income",
            "vat_default": "none",
        },
    )
    assert response.status_code == 200, response.get_json()

    body = director.get("/api/settings/payments").get_data(as_text=True)
    assert "live_secret_key" not in body  # секрет не отдаётся
    data = json.loads(body)
    assert data["kkt_provider"] == "yookassa"
    assert data["kkt_shop_id"] == "123456"
    assert data["kkt_secret_key_set"] is True
    assert data["receipt_ready"] is True
    assert data["missing_for_receipts"] == []
    # порядок касс в интерфейсе: АТОЛ первым (самый частый выбор у малого бизнеса)
    assert next(value for value, _ in data["provider_options"]) == "atol"


def test_unknown_provider_is_rejected(director):
    response = director.put("/api/settings/payments", json={"kkt_provider": "своя касса"})
    assert response.status_code == 400
    assert "провайдер" in response.get_json()["error"]


def test_offline_mode_ignores_provider_fields(director):
    director.put("/api/settings/payments", json={"payment_mode": "offline", "kkt_provider": "atol"})
    data = director.get("/api/settings/payments").get_json()
    assert data["payment_mode"] == "offline"
    assert data["missing_for_receipts"] == []  # в этом режиме ничего не требуем
