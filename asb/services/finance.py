"""Финансы: счёта, проводки, экспорт для бухгалтера."""

from __future__ import annotations

import csv
import logging
from io import StringIO

from ..extensions import db
from ..models import Account, CashTx
from ..security import record_audit
from ..validation import MAX_ID, parse_choice, parse_int, parse_money, parse_str

log = logging.getLogger("asb.finance")

TX_TYPES = ("in", "out")
CSV_HEADER = ("дата", "счёт", "тип", "сумма", "категория", "комментарий", "заказ")


def account_by_name(name: str) -> Account | None:
    return Account.query.filter_by(name=name).first()


def summary() -> list[dict]:
    out = []
    for account in Account.query.all():
        ins = (
            db.session.query(db.func.coalesce(db.func.sum(CashTx.amount), 0))
            .filter(CashTx.account_id == account.id, CashTx.type == "in")
            .scalar()
        )
        outs = (
            db.session.query(db.func.coalesce(db.func.sum(CashTx.amount), 0))
            .filter(CashTx.account_id == account.id, CashTx.type == "out")
            .scalar()
        )
        out.append(
            {
                "id": account.id,
                "name": account.name,
                "title": account.title,
                "ins": ins,
                "outs": outs,
                "balance": (account.opening or 0) + ins - outs,
            }
        )
    return out


def list_tx(limit: int = 300) -> list[dict]:
    rows = CashTx.query.order_by(CashTx.created_at.desc()).limit(limit).all()
    return [
        {
            "id": tx.id,
            "account": tx.account.title if tx.account else "?",
            "account_name": tx.account.name if tx.account else "?",
            "type": tx.type,
            "amount": tx.amount,
            "category": tx.category,
            "note": tx.note,
            "order_id": tx.order_id,
            "date": tx.created_at.strftime("%d.%m.%Y %H:%M"),
        }
        for tx in rows
    ]


def add_tx(payload: dict) -> CashTx:
    account_id = parse_int(payload.get("account_id"), "счёт", min_value=1, max_value=MAX_ID)
    account = Account.query.get(account_id)
    if not account:
        raise ValueError("неверные данные")
    tx_type = parse_choice(payload.get("type"), "тип", TX_TYPES)
    amount = parse_money(payload.get("amount"), "сумма", min_value=0.01)
    tx = CashTx(
        account_id=account.id,
        type=tx_type,
        amount=amount,
        category=parse_str(payload.get("category"), "категория", max_len=100),
        note=parse_str(payload.get("note"), "комментарий", max_len=500),
    )
    db.session.add(tx)
    db.session.commit()
    record_audit("finance_tx", entity="cash_tx", entity_id=tx.id, details=f"{tx_type} {amount:g} ₽")
    log.info("Финансовая операция: %s на %s", tx_type, amount)
    return tx


def delete_tx(tx_id: int) -> None:
    tx = CashTx.query.get_or_404(tx_id)
    if tx.order_id:
        raise ValueError("автопроводка")
    db.session.delete(tx)
    db.session.commit()
    record_audit("finance_tx_delete", entity="cash_tx", entity_id=tx_id, details=f"{tx.amount:g} ₽")
    log.info("Удалена финансовая операция #%s", tx_id)


def export_csv() -> str:
    buffer = StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer)
    writer.writerow(CSV_HEADER)
    for tx in CashTx.query.order_by(CashTx.created_at).all():
        writer.writerow(
            [
                tx.created_at.strftime("%d.%m.%Y %H:%M"),
                tx.account.title if tx.account else "",
                "приход" if tx.type == "in" else "расход",
                f"{tx.amount:.2f}",
                tx.category,
                tx.note,
                f"#{tx.order_id}" if tx.order_id else "",
            ]
        )
    log.info("Экспорт финансов в CSV")
    return buffer.getvalue()
