"""Оплата и касса: самоподключение, проверка связи, очередь фискальных чеков.

Сеть не используется: HTTP-вызовы провайдера подменяются, поэтому тесты проверяют
логику очереди, повторов и сообщений об ошибках, а не доступность чужих сервисов.
"""

from __future__ import annotations

import json

import pytest
import requests

from asb.models import FiscalReceipt
from asb.services import payments as payments_service
from asb.services import receipts as receipts_service

DIRECTOR_SETTINGS = {"name": "Кофе", "price": 100, "cost": 40, "stock": 10}


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("не json")
        return self._payload


def _configure_cloud(director, monkeypatch, *, token="tok-123456", test_mode=True):
    """Включить облачную кассу так, как это сделает предприниматель в интерфейсе."""
    response = director.put(
        "/api/settings/payments",
        json={
            "payment_mode": "cloud_kkt",
            "kkt_provider": "generic",
            "kkt_url": "https://kkt.example.org/api/v1/receipts",
            "kkt_token": token,
            "kkt_test_mode": test_mode,
            "org_name": "ИП Иванов",
            "org_inn": "770123456789",
            "org_address": "Москва, ул. Тестовая, 1",
            "tax_system": "usn_income",
            "vat_default": "none",
        },
    )
    assert response.status_code == 200, response.get_json()
    return response


def _sell(director, payment="terminal", qty=2):
    product_id = director.post("/api/products", json=DIRECTOR_SETTINGS).get_json()["id"]
    response = director.post(
        "/api/orders",
        json={"client_name": "Покупатель", "payment": payment, "items": [{"product_id": product_id, "qty": qty}]},
    )
    assert response.status_code == 200
    return response.get_json()["id"]


def test_default_mode_is_offline_and_needs_no_setup(director):
    """По умолчанию ничего настраивать не нужно: терминал работает сам по себе."""
    data = director.get("/api/settings/payments").get_json()
    assert data["payment_mode"] == "offline"
    assert data["review"][0] is True
    assert "без интеграции" in data["review"][1].lower()

    # в этом режиме чеки не создаются — приложение их не отправляет
    _sell(director)
    assert director.get("/api/receipts").get_json()["items"] == []


def test_cloud_kkt_setup_masks_secrets(director, monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    token = "super-secret-token"
    _configure_cloud(director, monkeypatch, token=token)

    body = director.get("/api/settings/payments").get_data(as_text=True)
    assert token not in body  # секрет не отдаётся наружу
    data = json.loads(body)
    assert data["kkt_token_set"] is True
    assert data["kkt_token_hint"].endswith(token[-4:])
    assert data["cloud_kkt_configured"] is True
    assert data["receipt_ready"] is True
    assert data["missing_for_receipts"] == []


def test_empty_secret_field_keeps_previous_token(director, monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    _configure_cloud(director, monkeypatch, token="first-token-987")

    # предприниматель меняет только название — токен не должен потеряться
    director.put("/api/settings/payments", json={"org_name": "ИП Петров", "kkt_token": ""})
    from asb.services.payment_settings import payment_settings

    config = payment_settings(director.application.config["ASB_SETTINGS"])
    assert config.kkt_token == "first-token-987"
    assert config.org_name == "ИП Петров"


@pytest.mark.parametrize(
    "payload,error_part",
    (
        ({"payment_mode": "непонятно"}, "режим оплаты"),
        ({"kkt_url": "kkt.example.org"}, "http"),
        ({"org_inn": "123"}, "ИНН"),
        ({"org_inn": "abcdefghij"}, "ИНН"),
        ({"tax_system": "нет такой"}, "налогообложения"),
        ({"vat_default": "42"}, "НДС"),
        ({"kkt_provider": "чужая касса"}, "провайдер"),
    ),
)
def test_setup_validation_gives_clear_errors(director, payload, error_part):
    response = director.put("/api/settings/payments", json=payload)
    assert response.status_code == 400
    assert error_part in response.get_json()["error"]


def test_check_reports_token_problem(director, monkeypatch):
    _configure_cloud(director, monkeypatch)
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(401, {"error": "bad token"}))
    result = director.post("/api/settings/payments/check").get_json()
    assert result["ok"] is False
    assert "токен" in result["message"].lower()


def test_check_reports_network_problem(director, monkeypatch):
    _configure_cloud(director, monkeypatch)

    def boom(*args, **kwargs):
        raise requests.ConnectionError("нет сети")

    monkeypatch.setattr(payments_service.requests, "get", boom)
    result = director.post("/api/settings/payments/check").get_json()
    assert result["ok"] is False
    assert "не отвечает" in result["message"].lower()


def test_check_requires_requisites(director, monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    director.put(
        "/api/settings/payments",
        json={
            "payment_mode": "cloud_kkt",
            "kkt_provider": "generic",
            "kkt_url": "https://kkt.example.org/receipts",
            "kkt_token": "t",
        },
    )
    result = director.post("/api/settings/payments/check").get_json()
    assert result["ok"] is False
    assert "ИНН" in result["message"]


def test_sale_enqueues_receipt_with_correct_payload(director, monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    _configure_cloud(director, monkeypatch)
    order_id = _sell(director, payment="terminal", qty=2)

    items = director.get("/api/receipts").get_json()["items"]
    assert len(items) == 1
    assert items[0]["order_id"] == order_id
    assert items[0]["status"] == "pending"
    assert items[0]["amount"] == 200
    assert items[0]["status_title"] == "ждёт отправки"

    from asb.services.payment_settings import payment_settings

    config = payment_settings(director.application.config["ASB_SETTINGS"])
    with director.application.app_context():
        receipt = FiscalReceipt.query.first()
        payload = json.loads(receipt.payload)
    assert payload["payment_type"] == "card"  # терминал -> оплата картой
    assert payload["total"] == 200
    assert payload["tax_system"] == config.tax_system
    assert payload["items"][0]["sum"] == 200
    assert payload["items"][0]["vat"] == config.vat_default


def test_queue_sends_receipts_and_records_fiscal_sign(director, monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    monkeypatch.setattr(
        payments_service.requests,
        "post",
        lambda *a, **k: FakeResponse(200, {"result": {"fiscal_sign": "1234567890", "receipt_id": "abc"}}),
    )
    _configure_cloud(director, monkeypatch)
    _sell(director)

    summary = director.post("/api/receipts/process").get_json()
    assert summary["summary"] == {"sent": 1, "failed": 0, "total": 1}
    item = director.get("/api/receipts").get_json()["items"][0]
    assert item["status"] == "sent"
    assert item["fiscal_sign"] == "1234567890"
    assert item["provider_receipt_id"] == "abc"
    assert item["status_title"] == "отправлен в ОФД"


def test_failed_receipt_is_kept_and_retried(director, monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    monkeypatch.setattr(payments_service.requests, "post", lambda *a, **k: FakeResponse(503, {"error": "касса занята"}))
    _configure_cloud(director, monkeypatch)
    _sell(director)

    director.post("/api/receipts/process")
    item = director.get("/api/receipts").get_json()["items"][0]
    assert item["status"] == "failed"
    assert "503" in item["last_error"]
    assert item["attempts"] == 1

    # касса ожила — повторная отправка проходит
    monkeypatch.setattr(payments_service.requests, "post", lambda *a, **k: FakeResponse(200, {"result": {"fd": "42"}}))
    retry = director.post(f"/api/receipts/{item['id']}/retry").get_json()
    assert retry["ok"] is True and retry["fiscal_sign"] == "42"
    assert director.get("/api/receipts").get_json()["items"][0]["status"] == "sent"


def test_sent_receipt_is_not_sent_twice(director, monkeypatch):
    """Повторная отправка уже отправленного чека создала бы дубль в ОФД."""
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    monkeypatch.setattr(payments_service.requests, "post", lambda *a, **k: FakeResponse(200, {"result": {"fd": "1"}}))
    _configure_cloud(director, monkeypatch)
    _sell(director)
    director.post("/api/receipts/process")

    receipt_id = director.get("/api/receipts").get_json()["items"][0]["id"]
    response = director.post(f"/api/receipts/{receipt_id}/retry")
    assert response.status_code == 400
    assert "дубль" in response.get_json()["error"]


def test_receipts_stop_after_max_attempts(director, app, monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    monkeypatch.setattr(payments_service.requests, "post", lambda *a, **k: FakeResponse(500, {}))
    _configure_cloud(director, monkeypatch)
    _sell(director)

    with app.app_context():
        receipt = FiscalReceipt.query.first()
        receipt.attempts = receipts_service.MAX_ATTEMPTS
        from asb.extensions import db

        db.session.commit()
        assert receipts_service.pending() == []


def test_offline_mode_does_not_send_but_explains(director):
    response = director.post("/api/receipts/test")
    assert response.status_code == 400
    assert "без интеграции" in response.get_json()["error"]

    help_data = director.get("/api/settings/payments/help").get_json()
    assert help_data["payment_mode"] == "offline"
    assert "cloud_kkt" in help_data["mode_titles"]
    help_fields = dict(help_data["help"])  # пары «поле -> подсказка»
    assert help_fields["kkt_url"]  # подсказка «где взять адрес API»
    # в режиме без интеграции ничего не «не хватает»: ИНН и реквизиты не нужны
    assert help_data["missing"] == []

    settings_data = director.get("/api/settings/payments").get_json()
    # порядок вариантов для интерфейса задаётся сервером (offline первым)
    assert next(value for value, _ in settings_data["mode_options"]) == "offline"
    assert settings_data["missing_for_receipts"] == []


def test_test_receipt_uses_test_contour(director, monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    sent: dict = {}

    def fake_post(url, json=None, **kwargs):
        sent.update(json or {})
        return FakeResponse(200, {"result": {"fd": "777"}})

    monkeypatch.setattr(payments_service.requests, "post", fake_post)
    _configure_cloud(director, monkeypatch, test_mode=True)

    result = director.post("/api/receipts/test").get_json()
    assert result["ok"] is True
    assert result["test_mode"] is True
    assert sent["test"] is True  # чек уходит в тестовый контур, а не в боевой ОФД
    assert sent["organization"]["inn"] == "770123456789"


def test_staff_cannot_change_payment_settings(staff):
    assert staff.get("/api/settings/payments").status_code == 403
    assert staff.put("/api/settings/payments", json={"payment_mode": "offline"}).status_code == 403
    assert staff.get("/api/receipts").status_code == 403
    assert staff.post("/api/receipts/process").status_code == 403
    # подсказки без секретов продавцу доступны
    assert staff.get("/api/settings/payments/help").status_code == 200


def test_background_sender_starts_with_app(settings):
    """Фоновый отправщик чеков поднимается вместе с приложением."""
    from asb import create_app

    application = create_app(settings, testing=True, start_background=True)
    scheduler = application.extensions.get("asb_receipt_scheduler")
    assert scheduler is not None and scheduler.is_alive()
    scheduler.stop()


def test_audit_records_payment_settings_change(director, monkeypatch):
    monkeypatch.setattr(payments_service.requests, "get", lambda *a, **k: FakeResponse(200, {"status": "ok"}))
    _configure_cloud(director, monkeypatch)
    actions = {row["action"] for row in director.get("/api/audit").get_json()}
    assert "payment_settings" in actions
