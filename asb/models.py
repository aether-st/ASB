"""Модели данных ASB.

ВАЖНО: имена таблиц и колонок совпадают с прежней схемой (product, "order",
order_item, account, cash_tx) — существующие базы клиентов продолжают работать
без пересоздания. Новая таблица audit_log добавляется миграцией.
"""

from __future__ import annotations

from datetime import datetime

from .extensions import db


class Product(db.Model):
    __tablename__ = "product"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    category = db.Column(db.String(100), default="")
    barcode = db.Column(db.String(50), unique=True, nullable=True, index=True)
    price = db.Column(db.Float, default=0)
    cost = db.Column(db.Float, default=0)
    stock = db.Column(db.Integer, default=0)

    def as_dict(self, *, with_cost: bool = True) -> dict:
        data = {
            "id": self.id,
            "name": self.name,
            "category": self.category or "",
            "barcode": self.barcode,
            "price": self.price,
            "stock": self.stock,
        }
        if with_cost:
            data["cost"] = self.cost
        return data


class Order(db.Model):
    __tablename__ = "order"

    id = db.Column(db.Integer, primary_key=True)
    client_name = db.Column(db.String(200), default="разовый клиент")
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)
    status = db.Column(db.String(20), default="new")
    payment = db.Column(db.String(20), default="cash")
    total = db.Column(db.Float, default=0)
    profit = db.Column(db.Float, default=0)
    created_by = db.Column(db.String(50), default="")
    items = db.relationship("OrderItem", backref="order", cascade="all, delete-orphan")


class OrderItem(db.Model):
    __tablename__ = "order_item"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=False)
    product_name = db.Column(db.String(200))
    qty = db.Column(db.Integer, nullable=False)
    price = db.Column(db.Float, nullable=False)
    cost = db.Column(db.Float, nullable=False)


class Account(db.Model):
    __tablename__ = "account"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(30), unique=True)
    title = db.Column(db.String(100))
    opening = db.Column(db.Float, default=0)


class CashTx(db.Model):
    __tablename__ = "cash_tx"

    id = db.Column(db.Integer, primary_key=True)
    account_id = db.Column(db.Integer, db.ForeignKey("account.id"), nullable=False)
    type = db.Column(db.String(5))
    amount = db.Column(db.Float, nullable=False)
    category = db.Column(db.String(100), default="")
    note = db.Column(db.String(500), default="")
    order_id = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)
    account = db.relationship("Account")


class AuditLog(db.Model):
    """Журнал действий: отмены заказов, закупки, восстановление базы, вход директора.

    Записи неизменяемы: правку и удаление запрещают триггеры базы (см. asb/schema.py).
    """

    __tablename__ = "audit_log"

    id = db.Column(db.Integer, primary_key=True)
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)
    username = db.Column(db.String(50), default="")
    action = db.Column(db.String(50), nullable=False)
    entity = db.Column(db.String(50), default="")
    entity_id = db.Column(db.String(50), default="")
    details = db.Column(db.String(1000), default="")
    ip = db.Column(db.String(64), default="")

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "created_at": self.created_at.strftime("%d.%m.%Y %H:%M:%S") if self.created_at else "",
            "username": self.username,
            "action": self.action,
            "entity": self.entity,
            "entity_id": self.entity_id,
            "details": self.details,
            "ip": self.ip,
        }


class FiscalReceipt(db.Model):
    """Очередь и журнал фискальных чеков.

    Чек нельзя потерять: интернет или касса могут отвалиться в момент продажи,
    поэтому чек сначала сохраняется со статусом `pending`, а отправляется фоновым
    обработчиком с повторами. Статусы: pending / sent / failed / skipped.
    """

    __tablename__ = "fiscal_receipt"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.now, index=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    status = db.Column(db.String(20), default="pending", index=True)
    provider = db.Column(db.String(30), default="")
    attempts = db.Column(db.Integer, default=0)
    amount = db.Column(db.Float, default=0)
    payload = db.Column(db.Text, default="")
    fiscal_sign = db.Column(db.String(50), default="")
    provider_receipt_id = db.Column(db.String(100), default="")
    last_error = db.Column(db.String(500), default="")

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "order_id": self.order_id,
            "created_at": self.created_at.strftime("%d.%m.%Y %H:%M") if self.created_at else "",
            "sent_at": self.sent_at.strftime("%d.%m.%Y %H:%M") if self.sent_at else "",
            "status": self.status,
            "provider": self.provider,
            "attempts": self.attempts,
            "amount": self.amount,
            "fiscal_sign": self.fiscal_sign,
            "provider_receipt_id": self.provider_receipt_id,
            "last_error": self.last_error,
        }
