"""Оплата и касса: самоподключение облачной кассы, проверка связи, журнал чеков.

Интерфейс рассчитан на предпринимателя без технического опыта: рядом с каждым полем
объяснение и подсказка, где взять значение, кнопка «Проверить связь» и журнал чеков
с понятными статусами. Секреты наружу не отдаются — только признак «задан».
"""

from __future__ import annotations

import logging

from flask import Blueprint, jsonify

from ..models import FiscalReceipt
from ..runtime import json_body, settings
from ..security import director_required, login_required, record_audit
from ..services import receipts as receipts_service
from ..services.payment_settings import (
    PaymentSettings,
    load_payment_settings,
    payment_settings,
    save_payment_settings,
)
from ..services.payments import PaymentError, get_provider

log = logging.getLogger("asb.api.payments")
bp = Blueprint("payments", __name__)


def _current() -> PaymentSettings:
    return payment_settings(settings())


@bp.route("/api/settings/payments")
@login_required
@director_required
def api_payment_settings():
    """Текущие настройки оплаты (секреты — только признаком «задан»)."""
    config = _current()
    data = config.public()
    data["review"] = get_provider(config).check()
    data["queue"] = receipts_service.queue_state()
    return jsonify(data)


@bp.route("/api/settings/payments", methods=["PUT"])
@login_required
@director_required
def api_payment_settings_save():
    """Сохранить настройки. Пустое поле секрета означает «оставить как было»."""
    payload = json_body()
    config = _current()
    try:
        save_payment_settings(settings().env_file, config, payload)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    record_audit("payment_settings", entity="settings", details=f"режим: {config.payment_mode}")
    ok, message = get_provider(config).check()
    return jsonify({"ok": True, "check": {"ok": ok, "message": message}, "settings": config.public()})


@bp.route("/api/settings/payments/check", methods=["POST"])
@login_required
@director_required
def api_payment_settings_check():
    """Проверить связь с кассой, ничего не сохраняя (использует текущие настройки)."""
    config = _current()
    ok, message = get_provider(config).check()
    return jsonify({"ok": ok, "message": message})


@bp.route("/api/receipts")
@login_required
@director_required
def api_receipts():
    """Журнал фискальных чеков."""
    return jsonify({"items": receipts_service.list_receipts(), "queue": receipts_service.queue_state()})


@bp.route("/api/receipts/process", methods=["POST"])
@login_required
@director_required
def api_receipts_process():
    """Разослать очередь прямо сейчас (не дожидаясь фонового обработчика)."""
    summary = receipts_service.process_pending()
    return jsonify({"ok": True, "summary": summary, "queue": receipts_service.queue_state()})


@bp.route("/api/receipts/<int:receipt_id>/retry", methods=["POST"])
@login_required
@director_required
def api_receipt_retry(receipt_id: int):
    """Отправить чек повторно после устранения причины ошибки."""
    try:
        receipt = receipts_service.retry(receipt_id)
    except PaymentError as exc:
        return jsonify({"error": str(exc)}), 400
    if receipt.status != "sent":
        return jsonify({"error": receipt.last_error or "не удалось отправить чек"}), 400
    return jsonify({"ok": True, "fiscal_sign": receipt.fiscal_sign, "queue": receipts_service.queue_state()})


@bp.route("/api/receipts/test", methods=["POST"])
@login_required
@director_required
def api_receipt_test():
    """Проверить отправку чека: создаёт запись в очереди на символическую сумму.

    В тестовом режиме кассы чек уходит в тестовый контур, иначе это будет реальный
    фискальный документ — поэтому интерфейс предупреждает об этом заранее.
    """
    config = _current()
    if config.payment_mode == "offline":
        return jsonify({"error": "Выбран режим без интеграции — чеки не отправляются"}), 400
    from ..extensions import db

    receipt = FiscalReceipt(
        order_id=None,
        status="pending",
        provider=get_provider(config).name,
        amount=0,
        payload='{"test": true, "items": [], "total": 0, "comment": "проверка связи"}',
    )
    db.session.add(receipt)
    db.session.commit()
    receipt = receipts_service.send(receipt, config)
    return jsonify(
        {
            "ok": receipt.status == "sent",
            "status": receipt.status,
            "error": receipt.last_error,
            "fiscal_sign": receipt.fiscal_sign,
            "test_mode": config.kkt_test_mode,
        }
    )


@bp.route("/api/settings/payments/help")
@login_required
def api_payment_help():
    """Подсказки для предпринимателя (доступны и продавцу — без секретов)."""
    config = load_payment_settings(settings().env_file)
    data = config.public()
    ok, message = get_provider(config).check() if config.payment_mode != "offline" else (True, "")
    return jsonify(
        {
            "payment_mode": data["payment_mode"],
            "mode_titles": data["mode_titles"],
            "help": data["help"],
            "missing": data["missing_for_receipts"],
            "receipt_ready": data["receipt_ready"],
            "message": message,
            "ok": ok,
        }
    )
