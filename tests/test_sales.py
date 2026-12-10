"""Продажи, склад и денежные проводки."""

from __future__ import annotations


def _product(director, **overrides) -> int:
    payload = {"name": "Кофе", "price": 1450, "cost": 980, "stock": 10}
    payload.update(overrides)
    return director.post("/api/products", json=payload).get_json()["id"]


def test_order_decrements_stock_and_writes_cash_tx(director):
    product_id = _product(director, stock=10)
    response = director.post(
        "/api/orders",
        json={"client_name": "Анна", "payment": "cash", "items": [{"product_id": product_id, "qty": 2}]},
    )
    assert response.status_code == 200
    assert response.get_json()["total"] == 2900

    product = next(p for p in director.get("/api/products").get_json() if p["id"] == product_id)
    assert product["stock"] == 8

    orders = director.get("/api/orders").get_json()
    assert orders[0]["client"] == "Анна"
    assert orders[0]["profit"] == 940  # (1450-980)*2
    assert orders[0]["created_by"] == "director"

    money = director.get("/api/finance/summary").get_json()
    cash = next(a for a in money if a["name"] == "cash")
    assert cash["ins"] == 2900
    assert cash["balance"] == 2900

    tx = director.get("/api/finance/tx").get_json()
    assert tx[0]["category"] == "выручка"
    assert tx[0]["order_id"] == orders[0]["id"]


def test_order_without_stock_is_rejected(director):
    product_id = _product(director, stock=1)
    response = director.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 5}]}
    )
    assert response.status_code == 400
    assert "Не хватает остатка" in response.get_json()["error"]
    product = next(p for p in director.get("/api/products").get_json() if p["id"] == product_id)
    assert product["stock"] == 1


def test_order_to_bank_account_uses_bank(director):
    product_id = _product(director)
    director.post(
        "/api/orders", json={"payment": "bank", "items": [{"product_id": product_id, "qty": 1}]}
    )
    bank = next(a for a in director.get("/api/finance/summary").get_json() if a["name"] == "bank")
    assert bank["ins"] == 1450


def test_cancel_order_restores_stock_removes_tx_and_keeps_audit_trail(director):
    product_id = _product(director, stock=5)
    order_id = director.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 3}]}
    ).get_json()["id"]

    assert director.put(f"/api/orders/{order_id}/status", json={"status": "cancelled"}).status_code == 200

    product = next(p for p in director.get("/api/products").get_json() if p["id"] == product_id)
    assert product["stock"] == 5
    assert director.get("/api/finance/tx").get_json() == []
    orders = director.get("/api/orders").get_json()
    assert orders[0]["status"] == "cancelled"


def test_cancelled_order_is_not_in_today_revenue(director):
    product_id = _product(director, price=500, stock=5)
    order_id = director.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 2}]}
    ).get_json()["id"]
    director.put(f"/api/orders/{order_id}/status", json={"status": "cancelled"})
    today = director.get("/api/today").get_json()
    assert today["revenue"] == 0
    assert today["orders_today"] == 0


def test_restore_cancelled_order_returns_stock_and_tx(director):
    product_id = _product(director, stock=5, price=100)
    order_id = director.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 2}]}
    ).get_json()["id"]
    director.put(f"/api/orders/{order_id}/status", json={"status": "cancelled"})
    director.put(f"/api/orders/{order_id}/status", json={"status": "new"})

    product = next(p for p in director.get("/api/products").get_json() if p["id"] == product_id)
    assert product["stock"] == 3
    assert director.get("/api/finance/tx").get_json()[0]["amount"] == 200


def test_purchase_increases_stock_and_writes_expense(director):
    product_id = _product(director, stock=1, cost=100)
    response = director.post("/api/purchase", json={"product_id": product_id, "qty": 5, "cost": 120})
    assert response.status_code == 200
    assert response.get_json() == {"ok": True, "stock": 6, "total": 600}

    product = next(p for p in director.get("/api/products").get_json() if p["id"] == product_id)
    assert product["cost"] == 120
    cash = next(a for a in director.get("/api/finance/summary").get_json() if a["name"] == "cash")
    assert cash["outs"] == 600


def test_purchase_without_cost_adds_stock_without_money_move(director):
    """Оприходование без цены: склад растёт, денег не двигаем (действие попадает в журнал)."""
    product_id = _product(director, stock=1, cost=100)
    response = director.post("/api/purchase", json={"product_id": product_id, "qty": 2, "cost": 0})
    assert response.status_code == 200
    assert response.get_json()["total"] == 0
    cash = next(a for a in director.get("/api/finance/summary").get_json() if a["name"] == "cash")
    assert cash["outs"] == 0


def test_automatic_tx_cannot_be_deleted(director):
    product_id = _product(director)
    director.post("/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 1}]})
    tx = director.get("/api/finance/tx").get_json()[0]
    response = director.delete(f"/api/finance/tx/{tx['id']}")
    assert response.status_code == 400
    assert response.get_json()["error"] == "автопроводка"


def test_manual_tx_can_be_deleted(director):
    created = director.post(
        "/api/finance/tx", json={"account_id": 1, "type": "out", "amount": 100, "category": "аренда"}
    ).get_json()["id"]
    assert director.delete(f"/api/finance/tx/{created}").status_code == 200


def test_today_and_stats_shapes(director):
    product_id = _product(director, price=300, cost=100, stock=5)
    director.post("/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 2}]})

    today = director.get("/api/today").get_json()
    assert set(today) == {"revenue", "orders_today", "low_stock", "new_orders", "profit"}
    assert today["revenue"] == 600
    assert today["profit"] == 400

    stats = director.get("/api/stats").get_json()
    assert {"revenue", "orders_today", "orders_total", "products", "low_stock", "recent", "profit"} <= set(stats)


def test_staff_stats_has_no_profit(staff, director):
    product_id = _product(director, price=300, cost=100, stock=5)
    director.post("/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 1}]})
    assert "profit" not in staff.get("/api/today").get_json()
    assert "profit" not in staff.get("/api/stats").get_json()


def test_finance_csv_export_has_header_and_rows(director):
    product_id = _product(director)
    director.post("/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 1}]})
    response = director.get("/api/finance/export")
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert text.startswith("\ufeffдата,счёт,тип,сумма,категория,комментарий,заказ")
    assert "выручка" in text
