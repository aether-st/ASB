"""Очередь фискальных чеков: сохранить, отправить, повторить, показать.

Принципы:

* продажа никогда не ждёт кассу — чек сначала попадает в базу со статусом ``pending``;
* отправка идёт фоновым обработчиком, при ошибке попытки повторяются с ограничением;
* в режиме «без интеграции» чеки не создаются вовсе (приложение их не отправляет),
  но интерфейс честно предупреждает об этом предпринимателя;
* статус и ошибку видно в «Управлении», чек можно отправить повторно вручную.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime

from ..extensions import db
from ..models import FiscalReceipt, Order
from ..security import record_audit
from .payment_settings import PaymentSettings, payment_settings
from .payments import PaymentError, get_provider

log = logging.getLogger("asb.receipts")

MAX_ATTEMPTS = 5
BATCH_SIZE = 20
STATUS_TITLES = {
    "pending": "ждёт отправки",
    "sent": "отправлен в ОФД",
    "failed": "ошибка",
    "skipped": "не требуется",
}


def receipt_payload(order: Order, config: PaymentSettings) -> dict:
    """Данные чека: позиции, суммы, ставка НДС и признаки расчёта."""
    items = []
    for item in order.items:
        items.append(
            {
                "name": item.product_name,
                "quantity": item.qty,
                "price": round(item.price, 2),
                "sum": round(item.price * item.qty, 2),
                "vat": config.vat_default,
                "payment_method": "full_payment",
                "payment_subject": "goods",
            }
        )
    return {
        "client": order.client_name,
        "order_id": order.id,
        "total": round(order.total, 2),
        "payment_type": {"cash": "cash", "bank": "bank_transfer", "terminal": "card"}.get(order.payment, "card"),
        "tax_system": config.tax_system,
        "items": items,
    }


def enqueue_for_order(order: Order, config: PaymentSettings | None = None) -> FiscalReceipt | None:
    """Поставить чек в очередь после продажи. Возвращает запись или None (режим без интеграции)."""
    config = config or payment_settings(_settings_of_current_app())
    if config.payment_mode == "offline":
        return None  # приложение чеки не отправляет — это отдельный, честно обозначенный режим
    payload = receipt_payload(order, config)
    receipt = FiscalReceipt(
        order_id=order.id,
        status="pending",
        provider=get_provider(config).name,
        amount=round(order.total, 2),
        payload=json.dumps(payload, ensure_ascii=False),
    )
    db.session.add(receipt)
    db.session.commit()
    log.info("Чек по заказу #%s поставлен в очередь (id %s)", order.id, receipt.id)
    return receipt


def _settings_of_current_app():
    from ..runtime import settings

    return settings()


def pending(limit: int = BATCH_SIZE) -> list[FiscalReceipt]:
    return (
        FiscalReceipt.query.filter(FiscalReceipt.status.in_(("pending", "failed")))
        .filter(FiscalReceipt.attempts < MAX_ATTEMPTS)
        .order_by(FiscalReceipt.created_at)
        .limit(limit)
        .all()
    )


def send(receipt: FiscalReceipt, config: PaymentSettings | None = None) -> FiscalReceipt:
    """Отправить один чек. Ошибки не выбрасываются — пишутся в запись."""
    config = config or payment_settings(_settings_of_current_app())
    provider = get_provider(config)
    receipt.attempts = (receipt.attempts or 0) + 1
    receipt.provider = provider.name
    try:
        data = json.loads(receipt.payload) if receipt.payload else {}
    except json.JSONDecodeError:
        data = {}
    result = provider.send(data)
    if result.ok:
        receipt.status = "sent"
        receipt.sent_at = datetime.now()
        receipt.fiscal_sign = result.fiscal_sign[:50]
        receipt.provider_receipt_id = result.provider_receipt_id[:100]
        receipt.last_error = ""
        log.info("Чек #%s отправлен (ФПД %s)", receipt.id, receipt.fiscal_sign or "—")
    else:
        receipt.status = "failed"
        receipt.last_error = (result.error or "неизвестная ошибка")[:500]
        log.warning("Чек #%s не отправлен (попытка %s): %s", receipt.id, receipt.attempts, receipt.last_error)
    db.session.commit()
    return receipt


def process_pending(limit: int = BATCH_SIZE) -> dict:
    """Разобрать очередь: отправить всё, что ждёт. Возвращает сводку."""
    summary = {"sent": 0, "failed": 0, "total": 0}
    for receipt in pending(limit):
        summary["total"] += 1
        send(receipt)
        summary["sent" if receipt.status == "sent" else "failed"] += 1
    return summary


def list_receipts(limit: int = 100) -> list[dict]:
    rows = FiscalReceipt.query.order_by(FiscalReceipt.created_at.desc()).limit(limit).all()
    out = []
    for row in rows:
        data = row.as_dict()
        data["status_title"] = STATUS_TITLES.get(row.status, row.status)
        out.append(data)
    return out


def retry(receipt_id: int, config: PaymentSettings | None = None) -> FiscalReceipt:
    receipt = FiscalReceipt.query.get_or_404(receipt_id)
    if receipt.status == "sent":
        raise PaymentError("Чек уже отправлен — повторная отправка создаст дубль в ОФД")
    receipt.attempts = 0
    receipt.status = "pending"
    db.session.commit()
    record_audit("receipt_retry", entity="receipt", entity_id=receipt_id)
    return send(receipt, config)


def queue_state() -> dict:
    """Сводка для интерфейса: сколько чеков ждёт, сколько с ошибкой."""
    waiting = FiscalReceipt.query.filter_by(status="pending").count()
    failed = FiscalReceipt.query.filter_by(status="failed").count()
    sent = FiscalReceipt.query.filter_by(status="sent").count()
    return {"pending": waiting, "failed": failed, "sent": sent}


class ReceiptScheduler(threading.Thread):
    """Фоновый отправщик чеков: разбирает очередь, пока приложение работает."""

    def __init__(self, app, interval_seconds: int = 30) -> None:
        super().__init__(name="asb-receipts", daemon=True)
        self.app = app
        self.interval = max(5, interval_seconds)
        self._stop = threading.Event()

    def run(self) -> None:  # pragma: no cover - проверяется вручную
        while not self._stop.wait(self.interval):
            try:
                with self.app.app_context():
                    summary = process_pending()
                    if summary["total"]:
                        log.info("Очередь чеков: отправлено %s, ошибок %s", summary["sent"], summary["failed"])
            except Exception as exc:
                log.warning("Ошибка обработки очереди чеков: %s", exc)

    def stop(self) -> None:
        self._stop.set()


def start_receipt_scheduler(app, interval_seconds: int = 30) -> ReceiptScheduler:
    scheduler = ReceiptScheduler(app, interval_seconds)
    scheduler.start()
    return scheduler
