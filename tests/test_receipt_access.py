"""Доступ к чеку: продавец видит только свои чеки (аудит: был IDOR)."""

from __future__ import annotations

from conftest import example_product


def _order(director, product_id: int, client: str = "Клиент") -> int:
    response = director.post(
        "/api/orders",
        json={"client_name": client, "payment": "cash", "items": [{"product_id": product_id, "qty": 1}]},
    )
    assert response.status_code == 200
    return response.get_json()["id"]


def test_director_opens_any_receipt(director, staff):
    product_id = example_product(director, price=100, stock=5)
    order_id = _order(director, product_id)
    assert director.get(f"/receipt/{order_id}").status_code == 200
    assert director.get(f"/receipt/{order_id}").get_data(as_text=True).count("Чек") >= 1


def test_staff_cannot_open_foreign_receipt(director, staff, app):
    """Заказ создал директор — продавцу чужой чек не отдаём."""
    product_id = example_product(director, price=100, stock=5)
    order_id = _order(director, product_id, client="Чужой заказ")
    assert staff.get(f"/receipt/{order_id}").status_code == 403


def test_staff_opens_own_receipt(app, director):
    """Продавец оформляет продажу сам — свой чек доступен."""
    from conftest import STAFF_PASSWORD

    staff = app.test_client()
    assert staff.post("/api/auth/login", json={"username": "staff", "password": STAFF_PASSWORD}).status_code == 200
    product_id = example_product(director, price=100, stock=5)
    own_order = _order(staff, product_id, client="Своя продажа")
    response = staff.get(f"/receipt/{own_order}")
    assert response.status_code == 200
    assert "Чек" in response.get_data(as_text=True)


def test_unknown_receipt_is_404(director):
    assert director.get("/receipt/999999").status_code == 404


def test_denied_receipt_is_recorded_in_journal(director, staff):
    product_id = example_product(director, price=100, stock=5)
    order_id = _order(director, product_id)
    assert staff.get(f"/receipt/{order_id}").status_code == 403
    rows = director.get("/api/audit?action=receipt_denied").get_json()
    assert rows and rows[0]["username"] == "staff"
