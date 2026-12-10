"""Валидация данных: никаких 500-х и «мусорных» значений (по итогам аудита)."""

from __future__ import annotations

import json

import pytest

HOSTILE_VALUES = [None, "", "abc", -1, -99999, 0, 1e999, float("nan"), [], {}, True, "1e999", "0x10", "  "]


@pytest.mark.parametrize("value", HOSTILE_VALUES)
def test_product_price_never_returns_5xx(director, value):
    response = director.post("/api/products", json={"name": "мусор", "price": value})
    assert response.status_code in (200, 400), response.get_data(as_text=True)
    if response.status_code == 200:
        director.delete(f"/api/products/{response.get_json()['id']}")


def test_non_numeric_price_is_400_not_500(director):
    response = director.post("/api/products", json={"name": "мусор", "price": "abc"})
    assert response.status_code == 400
    assert "число" in response.get_json()["error"]


@pytest.mark.parametrize(
    "payload",
    (
        {"name": "x", "price": -100},
        {"name": "x", "cost": -50},
        {"name": "x", "stock": -7},
    ),
)
def test_negative_numbers_are_rejected(director, payload):
    """Отрицательная цена/закупка/остаток ломали аналитику склада."""
    response = director.post("/api/products", json=payload)
    assert response.status_code == 400
    assert "не может быть меньше" in response.get_json()["error"]


def test_product_without_name_is_400(director):
    assert director.post("/api/products", json={"price": 1}).status_code == 400


def test_too_long_name_is_400(director):
    response = director.post("/api/products", json={"name": "я" * 500, "price": 1})
    assert response.status_code == 400


def test_duplicate_barcode_is_400(director):
    director.post("/api/products", json={"name": "A", "barcode": "4600000000017", "price": 1})
    response = director.post("/api/products", json={"name": "B", "barcode": "4600000000017", "price": 1})
    assert response.status_code == 400
    assert response.get_json()["error"] == "штрихкод занят"


def test_bad_barcode_characters_are_400(director):
    response = director.post("/api/products", json={"name": "A", "barcode": "../../etc/passwd", "price": 1})
    assert response.status_code == 400


def test_order_with_unknown_product_is_400(director):
    response = director.post("/api/orders", json={"payment": "cash", "items": [{"product_id": 999, "qty": 1}]})
    assert response.status_code == 400
    assert response.get_json()["error"] == "товар не найден"


@pytest.mark.parametrize("qty", (0, -3, "abc", None, 10**9))
def test_order_with_bad_qty_is_400(director, qty):
    product_id = director.post("/api/products", json={"name": "Т", "price": 10, "stock": 5}).get_json()["id"]
    response = director.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": qty}]}
    )
    assert response.status_code == 400


def test_order_with_bad_payment_is_400(director):
    product_id = director.post("/api/products", json={"name": "Т", "price": 10, "stock": 5}).get_json()["id"]
    response = director.post(
        "/api/orders", json={"payment": "crypto", "items": [{"product_id": product_id, "qty": 1}]}
    )
    assert response.status_code == 400


def test_order_items_must_be_a_list(director):
    response = director.post("/api/orders", json={"payment": "cash", "items": "не список"})
    assert response.status_code == 400


def test_finance_tx_validation(director):
    assert director.post("/api/finance/tx", json={"account_id": 1, "type": "out", "amount": -5}).status_code == 400
    assert director.post("/api/finance/tx", json={"account_id": 1, "type": "hack", "amount": 5}).status_code == 400
    assert director.post("/api/finance/tx", json={"account_id": 999, "type": "in", "amount": 5}).status_code == 400
    assert director.post("/api/finance/tx", json={"account_id": 1, "type": "in", "amount": "abc"}).status_code == 400


def test_short_password_is_rejected(client):
    response = client.post("/api/auth/register", json={"username": "short", "password": "1"})
    assert response.status_code == 400


def test_restore_with_garbage_is_400_not_500(director):
    import io

    payload = json.dumps({"products": "не список"}).encode("utf-8")
    response = director.post(
        "/api/restore",
        data={"file": (io.BytesIO(payload), "b.json")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400


def test_restore_with_broken_json_is_400(director):
    import io

    response = director.post(
        "/api/restore",
        data={"file": (io.BytesIO(b"not a json at all"), "b.json")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "невалидный json"


def test_lookup_with_non_digit_code_does_not_call_external_service(director, monkeypatch):
    """Фикс SSRF: в URL внешнего справочника уходят только цифры."""

    from asb.services import products as products_service

    def explode(*args, **kwargs):  # pragma: no cover - не должен вызваться
        raise AssertionError("внешний запрос с нечисловым кодом")

    monkeypatch.setattr(products_service.requests, "get", explode)
    response = director.get("/api/lookup/..%2F..%2Fadmin")
    # маршрут с косой чертой либо не совпадает (404), либо отдаёт «не найдено» — главное, без внешнего запроса
    assert response.status_code in (200, 404)
    if response.status_code == 200:
        assert response.get_json() == {"found": False, "name": ""}


def test_unknown_route_is_404_json_for_api(director):
    response = director.get("/api/no-such-endpoint")
    assert response.status_code == 404
    assert "error" in response.get_json()
