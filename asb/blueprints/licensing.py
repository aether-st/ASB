"""Активация, код компьютера и приём оплаты."""

from __future__ import annotations

import logging
import uuid

import requests
from flask import Blueprint, jsonify, redirect, render_template, url_for

from ..licensing.tokens import LicenseError
from ..runtime import json_body, license_service, settings
from ..security import record_audit

log = logging.getLogger("asb.licensing")
bp = Blueprint("licensing", __name__)

TARIFFS = {
    "month": "499.00",
    "3month": "1299.00",
    "6month": "2399.00",
    "year": "4499.00",
}
YOOKASSA_URL = "https://api.yookassa.ru/v3/payments"


@bp.route("/activate")
def activate_page():
    service = license_service()
    if service.activated():
        return redirect(url_for("pages.dashboard"))
    state = service.state()
    return render_template(
        "activate.html", trial_active=state["trial_active"], trial_days_left=state["trial_days_left"]
    )


@bp.route("/api/activate", methods=["POST"])
def api_activate():
    payload = json_body()
    token = str(payload.get("key") or "").strip()
    try:
        result = license_service().activate(token)
    except LicenseError as exc:
        log.info("Активация отклонена: %s", exc)
        return jsonify({"error": str(exc) or "Неверный ключ"}), 400
    record_audit("license_activate", entity="license", details=f"тариф: {result.get('plan')}")
    return jsonify({"ok": True})


@bp.route("/api/get_machine_code")
def get_machine_code():
    return jsonify({"code": license_service().machine_code()})


@bp.route("/api/pay", methods=["POST"])
def create_payment():
    config = settings()
    if not config.yookassa_shop_id or not config.yookassa_secret_key:
        # 503: сервис не настроен — это не сбой обработчика и не ошибка клиента
        return jsonify({"error": "ЮKassa не настроена"}), 503

    payload = json_body()
    tariff = str(payload.get("tariff") or "month")
    amount = TARIFFS.get(tariff, TARIFFS["month"])
    body = {
        "amount": {"value": amount, "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": f"http://{config.host}:{config.port}/activate"},
        "description": f"ASB Лицензия ({tariff})",
    }
    try:
        response = requests.post(
            YOOKASSA_URL,
            auth=(config.yookassa_shop_id, config.yookassa_secret_key),
            json=body,
            headers={"Idempotence-Key": str(uuid.uuid4()), "Content-Type": "application/json"},
            timeout=10,
        )
        if response.status_code == 200:
            data = response.json()
            return jsonify({"ok": True, "payment_url": data["confirmation"]["confirmation_url"]})
        log.warning("ЮKassa ответила %s", response.status_code)
        return jsonify({"error": "Ошибка ЮKassa"}), 400
    except Exception as exc:
        log.error("Ошибка ЮKassa: %s", exc)
        return jsonify({"error": str(exc)}), 500
