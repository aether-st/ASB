"""Активация, код компьютера и приём оплаты."""

from __future__ import annotations

import logging
import uuid
from decimal import ROUND_HALF_UP, Decimal

import requests
from flask import Blueprint, jsonify, redirect, render_template, request, url_for

from ..licensing.machine import binding_for_code
from ..licensing.tokens import LicenseError, verify_token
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
#: Алфавит кода компьютера (Base32): ни I, ни O в нём нет.
MACHINE_CODE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"


def _platform_fee(amount: str, percent: float) -> str:
    """Добавить комиссию площадки к сумме тарифа.

    Комиссия нужна там, где эквайринг и налог платит продавец: покупатель видит
    итоговую сумму в форме оплаты ЮKassa. При ``percent = 0`` сумма не меняется.
    """
    base = Decimal(amount)
    if percent <= 0:
        return f"{base.quantize(Decimal('0.01'))}"
    fee = (base * Decimal(str(percent)) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{(base + fee).quantize(Decimal('0.01'))}"


def _machine_code_from(payload: dict) -> str:
    """Взять код компьютера из запроса.

    Клиент передаёт код, который видит у себя на экране активации: по нему
    сервис выдачи выпускает ключ. Если код не передан (старый клиент, локальная
    оплата), подставляем код этого компьютера — ключ будет привязан к нему.
    """
    raw = str(payload.get("machine_code") or "").strip()
    if not raw:
        return license_service().machine_code()
    normalized = "".join(char for char in raw.upper() if char.isalnum())
    # Буква I в Base32 не встречается, а код из одинаковых символов — это не код
    # компьютера: и то и другое означает опечатку или подделку.
    if (
        len(normalized) != 16
        or any(char not in MACHINE_CODE_ALPHABET for char in normalized)
        or "I" in normalized
        or len(set(normalized)) < 3
    ):
        raise LicenseError(
            "Код компьютера должен выглядеть как XXXX-XXXX-XXXX-XXXX. "
            "Скопируйте его с экрана активации."
        )
    return "-".join(normalized[index:index + 4] for index in range(0, 16, 4))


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


@bp.route("/api/order/status")
def order_status():
    """Отдать ключ, выпущенный сервисом выдачи лицензий, для этой активации.

    Приложение не ходит в сеть для проверки лицензии, но после оплаты покупателю
    нужно показать ключ. Этот обработчик обращается к сервису выдачи только когда
    клиент сам передал номер заказа (``order_id``), и отдаёт ключ лишь если его
    привязка совпадает с кодом этого компьютера — то есть ключ действительно наш.
    """
    config = settings()
    if not config.license_service_url:
        return jsonify({"error": "Сервис выдачи не настроен"}), 503
    order_id = str(request.args.get("order_id") or "").strip()
    if not order_id.isdigit():
        return jsonify({"error": "Нужен номер заказа"}), 400
    url = f"{config.license_service_url.rstrip('/')}/api/order/{order_id}"
    try:
        response = requests.get(url, timeout=8)
    except Exception as exc:
        log.warning("Сервис выдачи недоступен: %s", exc)
        return jsonify({"error": "Сервис выдачи недоступен"}), 502
    if response.status_code == 404:
        return jsonify({"error": "Заказ не найден"}), 404
    if response.status_code != 200:
        return jsonify({"error": "Сервис выдачи ответил ошибкой"}), 502
    data = response.json()
    token = str(data.get("key") or "").strip()
    if not token:
        return jsonify({"pending": True})
    local_binding = license_service().binding()
    try:
        info = verify_token(token, config.license_public_keys, machine_hash=local_binding)
    except LicenseError as exc:
        log.info("Ключ заказа %s не подошёл этому компьютеру: %s", order_id, exc)
        return jsonify({"error": "Ключ выпущен для другого компьютера"}), 409
    return jsonify({"key": token, "plan": info.plan_name, "expires": info.expires_at.date().isoformat()})


@bp.route("/api/pay", methods=["POST"])
def create_payment():
    """Создать платёж ЮKassa на выбранный тариф.

    В ``metadata`` уходит код компьютера и тариф: по ним сервис выдачи лицензий
    выпускает ключ сразу после подтверждения оплаты. Без этого покупатель платил,
    а ключ приходилось выдавать вручную.
    """
    config = settings()
    if not config.yookassa_shop_id or not config.yookassa_secret_key:
        # 503: сервис не настроен — это не сбой обработчика и не ошибка клиента
        return jsonify({"error": "ЮKassa не настроена"}), 503

    payload = json_body()
    tariff = str(payload.get("tariff") or "month")
    amount = TARIFFS.get(tariff, TARIFFS["month"])
    try:
        machine_code = _machine_code_from(payload)
    except LicenseError as exc:
        return jsonify({"error": str(exc)}), 400
    total = _platform_fee(amount, config.platform_fee_percent)

    # Номер заказа в сервисе выдачи: по нему экран активации заберёт готовый ключ.
    service_order = str(payload.get("order_id") or "").strip()

    return_url = config.payment_return_url or f"http://{config.host}:{config.port}/activate"
    body = {
        "amount": {"value": total, "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": return_url},
        "description": f"ASB Лицензия ({tariff})",
        "metadata": {
            "tariff": tariff,
            "machine_code": machine_code,
            "binding": binding_for_code(machine_code).hex(),
            "source": "asb-app",
            "order_id": service_order,
        },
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
            return jsonify(
                {
                    "ok": True,
                    "payment_url": data["confirmation"]["confirmation_url"],
                    "amount": total,
                    "tariff": tariff,
                    "machine_code": machine_code,
                    "order_id": service_order,
                }
            )
        log.warning("ЮKassa ответила %s", response.status_code)
        return jsonify({"error": "Ошибка ЮKassa"}), 400
    except Exception as exc:
        log.error("Ошибка ЮKassa: %s", exc)
        return jsonify({"error": str(exc)}), 500
