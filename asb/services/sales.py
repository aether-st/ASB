"""Продажи: заказы, статусы, сводки за сегодня."""

from __future__ import annotations

import logging
from datetime import datetime

from ..extensions import db
from ..models import CashTx, Order, OrderItem, Product
from ..security import record_audit
from ..validation import ValidationError, parse_choice, parse_items, parse_str
from .finance import account_by_name

log = logging.getLogger("asb.sales")

PAYMENTS = ("cash", "bank", "terminal")
STATUSES = ("new", "done", "cancelled")
DEFAULT_CLIENT = "разовый клиент"


def list_orders(is_director: bool) -> list[dict]:
    rows = Order.query.order_by(Order.created_at.desc()).all()
    out = []
    for order in rows:
        data = {
            "id": order.id,
            "client": order.client_name,
            "status": order.status,
            "payment": order.payment,
            "total": order.total,
            "date": order.created_at.strftime("%d.%m.%Y %H:%M"),
            "created_by": order.created_by,
            "items": [{"name": i.product_name, "qty": i.qty, "price": i.price} for i in order.items],
        }
        if is_director:
            data["profit"] = order.profit
        out.append(data)
    return out


def create_order(payload: dict, username: str) -> Order:
    client = parse_str(payload.get("client_name"), "клиент", max_len=200) or DEFAULT_CLIENT
    payment = parse_choice(payload.get("payment") or "cash", "оплата", PAYMENTS)
    items = parse_items(payload.get("items"))

    products: dict[int, Product] = {}
    for line in items:
        product = Product.query.get(line["product_id"])
        if not product:
            raise ValidationError("товар не найден")
        if product.stock < line["qty"]:
            raise ValidationError(f"Не хватает остатка: {product.name}")
        products[line["product_id"]] = product

    order = Order(client_name=client, payment=payment, created_by=username[:50])
    total = 0.0
    profit = 0.0
    for line in items:
        product = products[line["product_id"]]
        qty = line["qty"]
        product.stock -= qty
        total += product.price * qty
        profit += (product.price - product.cost) * qty
        order.items.append(
            OrderItem(product_id=product.id, product_name=product.name, qty=qty, price=product.price, cost=product.cost)
        )
    order.total = round(total, 2)
    order.profit = round(profit, 2)
    db.session.add(order)
    db.session.flush()

    account = account_by_name(payment)
    if account:
        db.session.add(
            CashTx(
                account_id=account.id,
                type="in",
                amount=order.total,
                category="выручка",
                note=f"заказ #{order.id}, {client}",
                order_id=order.id,
            )
        )
    db.session.commit()
    record_audit("order_create", entity="order", entity_id=order.id,
                 details=f"{client}, {order.total:g} ₽, оплата: {payment}, позиций: {len(items)}")
    # Фискальный чек: в режиме облачной кассы ставим в очередь (продажа ждать кассу не должна).
    try:
        from . import receipts as receipts_service

        receipts_service.enqueue_for_order(order)
    except Exception as exc:
        log.error("Не удалось поставить чек в очередь для заказа #%s: %s", order.id, exc)
    log.info("Создан заказ #%s на сумму %s (оплата: %s)", order.id, order.total, payment)
    return order


def set_status(order_id: int, status: object, *, is_director: bool, username: str) -> None:
    """Смена статуса заказа.

    Отмена — только директор: отмена возвращает остаток и убирает проводку из кассы,
    то есть меняет финансовую картину (для продавца это запрещено, см. аудит).
    """
    order = Order.query.get_or_404(order_id)
    new_status = parse_choice(status, "статус", STATUSES)
    if new_status == order.status:
        return
    if new_status == "cancelled" and not is_director:
        raise PermissionError("отмена заказа доступна только директору")

    if new_status == "cancelled":
        for item in order.items:
            product = Product.query.get(item.product_id)
            if product:
                product.stock += item.qty
        CashTx.query.filter_by(order_id=order.id).delete()
        record_audit("order_cancel", entity="order", entity_id=order.id,
                     details=f"заказ #{order.id} на {order.total:g} ₽ отменён ({username})")
    elif order.status == "cancelled":
        for item in order.items:
            product = Product.query.get(item.product_id)
            if product and product.stock < item.qty:
                raise ValidationError(f"не хватает остатка: {product.name}")
        for item in order.items:
            product = Product.query.get(item.product_id)
            if product:
                product.stock -= item.qty
        account = account_by_name(order.payment)
        if account:
            db.session.add(
                CashTx(
                    account_id=account.id,
                    type="in",
                    amount=order.total,
                    category="выручка",
                    note=f"заказ #{order.id} возвращён",
                    order_id=order.id,
                )
            )
        record_audit("order_restore", entity="order", entity_id=order.id, details=f"заказ #{order.id} восстановлен")
    order.status = new_status
    db.session.commit()
    if new_status != "cancelled" and order.status == new_status:
        record_audit("order_status", entity="order", entity_id=order.id, details=f"статус: {new_status}")
    log.info("Статус заказа #%s изменён на %s", order.id, new_status)


def today(is_director: bool) -> dict:
    day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_orders = Order.query.filter(Order.created_at >= day_start, Order.status != "cancelled").all()
    low = Product.query.filter(Product.stock <= 5).order_by(Product.stock).limit(5).all()
    new_orders = Order.query.filter_by(status="new").order_by(Order.created_at.desc()).limit(5).all()
    data = {
        "revenue": sum(order.total for order in today_orders),
        "orders_today": len(today_orders),
        "low_stock": [{"id": p.id, "name": p.name, "stock": p.stock} for p in low],
        "new_orders": [{"id": o.id, "client": o.client_name, "total": o.total} for o in new_orders],
    }
    if is_director:
        data["profit"] = sum(order.profit for order in today_orders)
    return data


def stats(is_director: bool) -> dict:
    day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_orders = Order.query.filter(Order.created_at >= day_start, Order.status != "cancelled").all()
    recent = Order.query.order_by(Order.created_at.desc()).limit(8).all()
    data = {
        "revenue": sum(order.total for order in today_orders),
        "orders_today": len(today_orders),
        "orders_total": Order.query.count(),
        "products": Product.query.count(),
        "low_stock": Product.query.filter(Product.stock <= 5).count(),
        "recent": [
            {
                "id": order.id,
                "client": order.client_name,
                "total": order.total,
                "status": order.status,
                "date": order.created_at.strftime("%d.%m %H:%M"),
            }
            for order in recent
        ],
    }
    if is_director:
        data["profit"] = sum(order.profit for order in today_orders)
    return data
