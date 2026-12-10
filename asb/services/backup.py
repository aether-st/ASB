"""Бэкапы: экспорт/восстановление JSON, ежедневные копии БД с ротацией."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from datetime import datetime
from io import BytesIO
from pathlib import Path

from ..db_durability import online_backup
from ..extensions import db
from ..models import Account, CashTx, Order, OrderItem, Product
from ..validation import ValidationError, parse_int, parse_money, parse_str

log = logging.getLogger("asb.backup")

BACKUP_VERSION = 1


def export_payload() -> dict:
    return {
        "version": BACKUP_VERSION,
        "created": datetime.now().isoformat(),
        "products": [
            {
                "id": p.id,
                "name": p.name,
                "category": p.category,
                "barcode": p.barcode,
                "price": p.price,
                "cost": p.cost,
                "stock": p.stock,
            }
            for p in Product.query.all()
        ],
        "accounts": [
            {"id": a.id, "name": a.name, "title": a.title, "opening": a.opening} for a in Account.query.all()
        ],
        "orders": [
            {
                "id": o.id,
                "client_name": o.client_name,
                "created_at": o.created_at.isoformat(),
                "status": o.status,
                "payment": o.payment,
                "total": o.total,
                "profit": o.profit,
                "created_by": o.created_by,
                "items": [
                    {
                        "id": i.id,
                        "order_id": i.order_id,
                        "product_id": i.product_id,
                        "product_name": i.product_name,
                        "qty": i.qty,
                        "price": i.price,
                        "cost": i.cost,
                    }
                    for i in o.items
                ],
            }
            for o in Order.query.all()
        ],
        "cash_tx": [
            {
                "id": t.id,
                "account_id": t.account_id,
                "type": t.type,
                "amount": t.amount,
                "category": t.category,
                "note": t.note,
                "order_id": t.order_id,
                "created_at": t.created_at.isoformat(),
            }
            for t in CashTx.query.all()
        ],
    }


def export_json_bytes() -> bytes:
    return json.dumps(export_payload(), ensure_ascii=False, indent=2).encode("utf-8")


def _as_datetime(value: object, field: str) -> datetime:
    text = parse_str(value, field, required=True, max_len=40)
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise ValidationError(f"{field}: неверная дата") from None


def _require_dicts(items: list, field: str) -> None:
    """Каждый элемент списка должен быть объектом (найдено фаззингом: [1,2,3] давал 500)."""
    if not all(isinstance(item, dict) for item in items):
        raise ValidationError(f"не бэкап ASB: {field} содержит не объекты")


def restore(payload: object) -> None:
    """Полностью заменить данные содержимым бэкапа. Всё проверяется до записи."""
    if not isinstance(payload, dict) or "products" not in payload:
        raise ValidationError("не бэкап ASB")
    products = payload.get("products") or []
    accounts = payload.get("accounts") or []
    orders = payload.get("orders") or []
    cash_tx = payload.get("cash_tx") or []
    if not all(isinstance(x, list) for x in (products, accounts, orders, cash_tx)):
        raise ValidationError("не бэкап ASB")
    _require_dicts(products, "товары")
    _require_dicts(accounts, "счета")
    _require_dicts(orders, "заказы")
    _require_dicts(cash_tx, "операции")

    clean_products = [
        {
            "id": parse_int(p.get("id"), "id товара", min_value=1),
            "name": parse_str(p.get("name"), "название товара", required=True, max_len=200),
            "category": parse_str(p.get("category"), "категория", max_len=100),
            "barcode": parse_str(p.get("barcode"), "штрихкод", max_len=50) or None,
            "price": parse_money(p.get("price"), "цена", max_value=10_000_000),
            "cost": parse_money(p.get("cost"), "закупка", max_value=10_000_000),
            "stock": parse_int(p.get("stock") or 0, "остаток", min_value=0),
        }
        for p in products
    ]
    clean_accounts = [
        {
            "id": parse_int(a.get("id"), "id счёта", min_value=1),
            "name": parse_str(a.get("name"), "имя счёта", required=True, max_len=30),
            "title": parse_str(a.get("title"), "название счёта", max_len=100),
            "opening": parse_money(a.get("opening"), "начальный остаток", max_value=10_000_000),
        }
        for a in accounts
    ]
    clean_orders = []
    for order in orders:
        items = order.get("items") or []
        if not isinstance(items, list):
            raise ValidationError("не бэкап ASB")
        _require_dicts(items, "позиции заказа")
        clean_orders.append(
            {
                "id": parse_int(order.get("id"), "id заказа", min_value=1),
                "client_name": parse_str(order.get("client_name"), "клиент", max_len=200),
                "created_at": _as_datetime(order.get("created_at"), "дата заказа"),
                "status": parse_str(order.get("status") or "new", "статус", max_len=20),
                "payment": parse_str(order.get("payment") or "cash", "оплата", max_len=20),
                "total": parse_money(order.get("total"), "сумма", max_value=10_000_000),
                "profit": parse_money(order.get("profit"), "прибыль", max_value=10_000_000),
                "created_by": parse_str(order.get("created_by"), "автор", max_len=50),
                "items": [
                    {
                        "id": parse_int(i.get("id"), "id позиции", min_value=1),
                        "order_id": parse_int(i.get("order_id"), "id заказа позиции", min_value=1),
                        "product_id": parse_int(i.get("product_id"), "id товара позиции", min_value=1),
                        "product_name": parse_str(i.get("product_name"), "название позиции", max_len=200),
                        "qty": parse_int(i.get("qty"), "количество", min_value=1),
                        "price": parse_money(i.get("price"), "цена позиции", max_value=10_000_000),
                        "cost": parse_money(i.get("cost"), "закупка позиции", max_value=10_000_000),
                    }
                    for i in items
                ],
            }
        )
    clean_tx = [
        {
            "id": parse_int(t.get("id"), "id операции", min_value=1),
            "account_id": parse_int(t.get("account_id"), "счёт операции", min_value=1),
            "type": parse_str(t.get("type") or "in", "тип операции", max_len=5),
            "amount": parse_money(t.get("amount"), "сумма операции", max_value=10_000_000),
            "category": parse_str(t.get("category"), "категория", max_len=100),
            "note": parse_str(t.get("note"), "комментарий", max_len=500),
            "order_id": parse_int(t["order_id"], "заказ операции", min_value=1) if t.get("order_id") else None,
            "created_at": _as_datetime(t.get("created_at"), "дата операции"),
        }
        for t in cash_tx
    ]

    # Проверка ссылочной целостности: SQLite не включает внешние ключи по умолчанию,
    # поэтому «полубаза» с висячими ссылками иначе прошла бы молча.
    account_ids = {a["id"] for a in clean_accounts}
    product_ids = {p["id"] for p in clean_products}
    order_ids = {o["id"] for o in clean_orders}
    for tx in clean_tx:
        if tx["account_id"] not in account_ids:
            raise ValidationError("не бэкап ASB: операция ссылается на неизвестный счёт")
        if tx["order_id"] is not None and tx["order_id"] not in order_ids:
            raise ValidationError("не бэкап ASB: операция ссылается на неизвестный заказ")
    for order in clean_orders:
        for item in order["items"]:
            if item["order_id"] != order["id"]:
                raise ValidationError("не бэкап ASB: позиция ссылается на другой заказ")
            if item["product_id"] not in product_ids:
                raise ValidationError("не бэкап ASB: позиция ссылается на неизвестный товар")

    try:
        CashTx.query.delete()
        OrderItem.query.delete()
        Order.query.delete()
        Product.query.delete()
        Account.query.delete()
        db.session.flush()
        for a in clean_accounts:
            db.session.add(Account(**a))
        for p in clean_products:
            db.session.add(Product(**p))
        for o in clean_orders:
            db.session.add(Order(**{k: v for k, v in o.items() if k != "items"}))
        for o in clean_orders:
            for i in o["items"]:
                db.session.add(OrderItem(**i))
        for t in clean_tx:
            db.session.add(CashTx(**t))
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    log.info("База восстановлена из бэкапа: товаров %s, заказов %s", len(clean_products), len(clean_orders))


def as_file(payload: bytes | None = None) -> BytesIO:
    buffer = BytesIO(payload if payload is not None else export_json_bytes())
    buffer.seek(0)
    return buffer


def write_backup_file(settings) -> Path | None:
    """Копия базы в backups/asb_ГГГГ-ММ-ДД.db через online-backup API SQLite.

    Копирование файла «на живую» (как было раньше) при WAL и параллельной записи
    может дать неконсистентный снимок, поэтому используется встроенный backup API.
    """
    settings.backups_dir.mkdir(parents=True, exist_ok=True)
    source = settings.db_path
    if not source.exists():
        return None
    target = settings.backups_dir / f"asb_{datetime.now():%Y-%m-%d}.db"
    if target.exists():
        return target
    try:
        online_backup(source, target)
    except sqlite3.Error as exc:
        log.error("Не удалось сделать копию базы: %s", exc)
        return None
    log.info("Создан бэкап базы: %s", target.name)
    return target


def rotate_backups(settings) -> int:
    """Оставить последние N файлов бэкапа, остальные удалить."""
    keep = max(1, settings.backup_keep)
    files = sorted(settings.backups_dir.glob("asb_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for path in files[keep:]:
        try:
            path.unlink()
            removed += 1
        except OSError as exc:  # pragma: no cover
            log.warning("Не удалось удалить старый бэкап %s: %s", path, exc)
    return removed


class BackupScheduler(threading.Thread):
    """Фоновый поток: раз в N часов делает копию БД (раньше бэкап был только при старте)."""

    def __init__(self, app, settings) -> None:
        super().__init__(name="asb-backup", daemon=True)
        self.app = app
        self.settings = settings
        self._stop = threading.Event()

    def run(self) -> None:  # pragma: no cover - проверяется вручную
        interval = max(60, self.settings.backup_interval_hours * 3600)
        while not self._stop.wait(interval):
            try:
                with self.app.app_context():
                    write_backup_file(self.settings)
                    rotate_backups(self.settings)
            except Exception as exc:
                log.warning("Ошибка фонового бэкапа: %s", exc)

    def stop(self) -> None:
        self._stop.set()


def start_backup_scheduler(app, settings) -> BackupScheduler:
    write_backup_file(settings)
    rotate_backups(settings)
    scheduler = BackupScheduler(app, settings)
    scheduler.start()
    return scheduler
