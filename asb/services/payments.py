"""Профили касс: АТОЛ Онлайн, ЮKassa и универсальный HTTP.

Задача — чтобы предприниматель выбрал кассу в списке и вставил данные из личного кабинета.
У профиля три обязанности: проверить связь, отправить чек, объяснить ошибку по-человечески.

Соответствие полей (проверяется тестами, поэтому маппинг всегда видно в диффе):

АТОЛ Онлайн (v4)
    POST {base}/{группа}/sell, заголовок ``Token``
    тело: timestamp, external_id, receipt{client, company{sno, inn, payment_address},
    items[{name, price, quantity, sum, payment_method, payment_object, vat{type}}],
    payments[{type, sum}], total}

ЮKassa (чеки, v3)
    POST {base}/receipts, Basic-авторизация (shop_id : секретный ключ),
    заголовок ``Idempotence-Key``
    тело: type=payment, send=true, customer{email|phone},
    items[{description, quantity, amount{value, currency}, vat_code, payment_subject, payment_mode}]
    проверка связи: GET {base}/me

Обе кассы требуют контакт покупателя (email или телефон). Если у продажи его нет,
подставляется «контакт по умолчанию» из настроек — так делают почти все небольшие точки.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import requests

from .payment_settings import PaymentSettings

log = logging.getLogger("asb.payments")

CHECK_TIMEOUT = 8
SEND_TIMEOUT = 15

ATOL_DEFAULT_URL = "https://online.atol.ru/possystem/v4"
YOOKASSA_DEFAULT_URL = "https://api.yookassa.ru/v3"

# Налогообложение: наши значения -> коды касс
ATOL_SNO = {
    "osn": "osn",
    "usn_income": "usn",
    "usn_income_expense": "usn2",
    "patent": "patent",
    "eshn": "esn",
}

# Ставка НДС: наши значения -> АТОЛ (vat.type) и ЮKassa (vat_code)
ATOL_VAT = {
    "none": "none",
    "0": "vat0",
    "10": "vat10",
    "20": "vat20",
    "5": "vat5",
    "7": "vat7",
}
YOOKASSA_VAT_CODE = {
    "none": 1,
    "0": 2,
    "10": 3,
    "20": 4,
    "5": 7,
    "7": 8,
}

# Способ оплаты заказа -> тип платежа в кассе
ATOL_PAYMENT_TYPE = {
    "cash": "cash",
    "terminal": "electronically",
    "bank": "electronically",
}


class PaymentError(Exception):
    """Ошибка оплаты/фискализации с текстом, который можно показать пользователю."""


@dataclass
class ReceiptResult:
    ok: bool
    fiscal_sign: str = ""
    provider_receipt_id: str = ""
    pending: bool = False
    error: str = ""
    raw: dict = field(default_factory=dict)


def _contact(config: PaymentSettings, receipt: dict) -> dict:
    """Контакт покупателя: из чека, иначе — заданный по умолчанию."""
    contact = str(receipt.get("client_contact") or config.kkt_client_contact or "").strip()
    if not contact:
        return {}
    return {"phone": contact} if contact.startswith("+") or contact.isdigit() else {"email": contact}


def _network_error(exc: Exception) -> str:
    return f"Касса не отвечает ({exc.__class__.__name__}). Проверьте интернет и адрес."


def _extract(data: Any, *keys: str) -> str:
    """Достать первое непустое значение по списку возможных ключей (в т.ч. вложенных)."""
    if not isinstance(data, dict):
        return ""
    for key in keys:
        for container in (data, data.get("payload") if isinstance(data.get("payload"), dict) else {},
                          data.get("result") if isinstance(data.get("result"), dict) else {}):
            value = container.get(key)
            if value not in (None, "", 0):
                return str(value)
    return ""


class BaseProvider:
    """Общий интерфейс провайдера."""

    name = "base"
    title = "Провайдер"

    def __init__(self, config: PaymentSettings) -> None:
        self.config = config

    def check(self) -> tuple[bool, str]:
        raise NotImplementedError

    def send(self, receipt: dict[str, Any]) -> ReceiptResult:
        raise NotImplementedError


class OfflineProvider(BaseProvider):
    """Терминал сам по себе: приложение чеки не отправляет."""

    name = "offline"
    title = "Терминал без интеграции"

    def check(self) -> tuple[bool, str]:
        return True, (
            "Режим без интеграции: оплата проходит на терминале, приложение учитывает сумму "
            "на счёте «Терминал». Фискальные чеки в ОФД приложение не отправляет — их даёт ваша ККМ "
            "или приложение банка."
        )

    def send(self, receipt: dict[str, Any]) -> ReceiptResult:
        return ReceiptResult(ok=False, error="Касса не подключена: выбран режим без интеграции")


class AtolOnlineProvider(BaseProvider):
    """АТОЛ Онлайн: облачная касса, продажа чеком через /possystem/v4."""

    name = "atol"
    title = "АТОЛ Онлайн"

    def _base(self) -> str:
        return (self.config.kkt_url or ATOL_DEFAULT_URL).rstrip("/")

    def _headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", "Token": self.config.kkt_token}

    def _sell_url(self) -> str:
        return f"{self._base()}/{self.config.kkt_group}/sell"

    def check(self) -> tuple[bool, str]:
        if not self.config.kkt_group:
            return False, "Не указан код группы АТОЛ — он есть в личном кабинете АТОЛ Онлайн."
        if not self.config.kkt_token:
            return False, "Не указан токен доступа к АТОЛ Онлайн."
        if not self.config.org_inn or not self.config.org_name:
            return False, "Заполните ИНН и название организации — без них чек не сформировать."
        if not self.config.kkt_client_contact:
            return False, (
                "Укажите «контакт покупателя по умолчанию» (e-mail или телефон): АТОЛ требует "
                "контакт в каждом чеке, а у разовых покупателей его нет."
            )
        try:
            response = requests.get(self._base(), timeout=CHECK_TIMEOUT)
        except requests.RequestException as exc:
            return False, _network_error(exc)
        if response.status_code >= 500:
            return False, f"АТОЛ Онлайн ответил ошибкой {response.status_code}. Попробуйте позже."
        return True, (
            "Настройки заполнены, служба АТОЛ доступна. Отправьте тестовый чек, чтобы убедиться, "
            "что группа и токен верные."
        )

    def build_payload(self, receipt: dict[str, Any]) -> dict:
        """Тело запроса продажи для АТОЛ Онлайн v4."""
        items = []
        for item in receipt.get("items", []):
            items.append(
                {
                    "name": str(item.get("name", ""))[:128],
                    "price": round(float(item.get("price", 0)), 2),
                    "quantity": round(float(item.get("quantity", 1)), 3),
                    "sum": round(float(item.get("sum", 0)), 2),
                    "payment_method": item.get("payment_method", "full_payment"),
                    "payment_object": item.get("payment_subject", "commodity"),
                    "vat": {"type": ATOL_VAT.get(str(item.get("vat", "none")), "none")},
                }
            )
        total = round(float(receipt.get("total", 0)), 2)
        payment_kind = ATOL_PAYMENT_TYPE.get(str(receipt.get("payment_type", "cash")), "cash")
        body = {
            "timestamp": datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
            "external_id": f"asb-{receipt.get('order_id') or 'test'}-{uuid.uuid4().hex[:8]}",
            "receipt": {
                "company": {
                    "sno": ATOL_SNO.get(self.config.tax_system, "usn"),
                    "inn": self.config.org_inn,
                    "payment_address": self.config.org_address or self.config.org_name,
                },
                "items": items,
                "payments": [{"type": payment_kind, "sum": total}],
                "total": total,
            },
        }
        contact = _contact(self.config, receipt)
        if contact:
            body["receipt"]["client"] = contact
        return body

    def send(self, receipt: dict[str, Any]) -> ReceiptResult:
        payload = self.build_payload(receipt)
        try:
            response = requests.post(
                self._sell_url(), json=payload, headers=self._headers(), timeout=SEND_TIMEOUT
            )
        except requests.RequestException as exc:
            return ReceiptResult(ok=False, error=_network_error(exc))

        text = (response.text or "")[:400]
        if response.status_code in (401, 403):
            return ReceiptResult(ok=False, error="АТОЛ отклонил токен: проверьте Token группы.")
        if response.status_code >= 400:
            return ReceiptResult(ok=False, error=f"АТОЛ ответил {response.status_code}", raw={"body": text})
        try:
            data = response.json()
        except ValueError:
            return ReceiptResult(ok=True, raw={"body": text})

        status = str(data.get("status") or "").lower()
        error = data.get("error") or {}
        if status == "fail" or error:
            message = error.get("text") if isinstance(error, dict) else str(error)
            return ReceiptResult(ok=False, error=str(message or "АТОЛ отказал в чеке")[:300], raw=data)
        if status == "wait":
            # чек принят и обрабатывается: фискальный признак появится после обработки
            return ReceiptResult(
                ok=True,
                pending=True,
                provider_receipt_id=str(data.get("uuid") or ""),
                raw=data,
            )
        return ReceiptResult(
            ok=True,
            fiscal_sign=_extract(data, "fiscal_document_number", "fiscal_receipt_number", "fiscal_document_attribute"),
            provider_receipt_id=str(data.get("uuid") or ""),
            raw=data,
        )


class YooKassaProvider(BaseProvider):
    """ЮKassa: отдельные чеки для налоговой (/v3/receipts)."""

    name = "yookassa"
    title = "ЮKassa (чеки)"

    def _base(self) -> str:
        return (self.config.kkt_url or YOOKASSA_DEFAULT_URL).rstrip("/")

    def _auth(self) -> tuple[str, str]:
        return (self.config.kkt_shop_id, self.config.kkt_secret_key)

    def check(self) -> tuple[bool, str]:
        if not self.config.kkt_shop_id or not self.config.kkt_secret_key:
            return False, "Укажите shop_id и секретный ключ из личного кабинета ЮKassa."
        if not self.config.kkt_client_contact:
            return False, (
                "Укажите «контакт покупателя по умолчанию» (e-mail или телефон): ЮKassa требует "
                "контакт в каждом чеке."
            )
        try:
            response = requests.get(f"{self._base()}/me", auth=self._auth(), timeout=CHECK_TIMEOUT)
        except requests.RequestException as exc:
            return False, _network_error(exc)
        if response.status_code in (401, 403):
            return False, "ЮKassa отклонила доступ: проверьте shop_id и секретный ключ."
        if response.status_code >= 400:
            return False, f"ЮKassa ответила {response.status_code} на проверку доступа."
        shop = response.json() if response.content else {}
        title = shop.get("account_id") or shop.get("shop_id") or ""
        return True, f"Магазин ЮKassa доступен{f' (№{title})' if title else ''}. Чеки можно отправлять."

    def build_payload(self, receipt: dict[str, Any]) -> dict:
        """Тело запроса чека для ЮKassa."""
        items = []
        for item in receipt.get("items", []):
            price = round(float(item.get("price", 0)), 2)
            items.append(
                {
                    "description": str(item.get("name", ""))[:128],
                    "quantity": f"{float(item.get('quantity', 1)):.2f}",
                    "amount": {"value": f"{price:.2f}", "currency": "RUB"},
                    "vat_code": YOOKASSA_VAT_CODE.get(str(item.get("vat", "none")), 1),
                    "payment_subject": item.get("payment_subject", "commodity"),
                    "payment_mode": item.get("payment_method", "full_payment"),
                }
            )
        body = {
            "type": "payment",
            "send": True,
            "items": items,
            "settlements": [
                {
                    "type": "prepayment" if receipt.get("payment_type") == "bank" else "cashless",
                    "amount": {"value": f"{round(float(receipt.get('total', 0)), 2):.2f}", "currency": "RUB"},
                }
            ],
        }
        contact = _contact(self.config, receipt)
        if contact:
            body["customer"] = contact
        return body

    def send(self, receipt: dict[str, Any]) -> ReceiptResult:
        payload = self.build_payload(receipt)
        try:
            response = requests.post(
                f"{self._base()}/receipts",
                json=payload,
                auth=self._auth(),
                headers={"Content-Type": "application/json", "Idempotence-Key": f"asb-{uuid.uuid4()}"},
                timeout=SEND_TIMEOUT,
            )
        except requests.RequestException as exc:
            return ReceiptResult(ok=False, error=_network_error(exc))

        text = (response.text or "")[:400]
        if response.status_code in (401, 403):
            return ReceiptResult(ok=False, error="ЮKassa отклонила доступ: проверьте shop_id и ключ.")
        if response.status_code >= 400:
            return ReceiptResult(ok=False, error=f"ЮKassa ответила {response.status_code}", raw={"body": text})
        try:
            data = response.json()
        except ValueError:
            return ReceiptResult(ok=True, raw={"body": text})

        status = str(data.get("status") or "").lower()
        if status == "canceled":
            return ReceiptResult(ok=False, error="ЮKassa отменила чек: проверьте настройки чека.", raw=data)
        return ReceiptResult(
            ok=True,
            pending=status == "pending",
            fiscal_sign=_extract(data, "fiscal_document_number", "fiscal_attribute"),
            provider_receipt_id=str(data.get("id") or ""),
            raw=data,
        )


class CloudKktProvider(BaseProvider):
    """Универсальный HTTP-профиль: подходит кассам с простым REST-приёмом чеков."""

    name = "generic"
    title = "Облачная касса (универсальный профиль)"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.config.kkt_token:
            headers["Authorization"] = f"Bearer {self.config.kkt_token}"
        return headers

    def _auth(self) -> tuple[str, str] | None:
        if self.config.kkt_login and self.config.kkt_password:
            return (self.config.kkt_login, self.config.kkt_password)
        return None

    def check(self) -> tuple[bool, str]:
        if not self.config.kkt_url:
            return False, "Не указан адрес API кассы — возьмите его в личном кабинете провайдера."
        if not (self.config.kkt_token or self.config.kkt_login):
            return False, "Не указан токен (или логин) доступа к кассе."
        if not self.config.org_inn or not self.config.org_name:
            return False, "Заполните ИНН и название организации — без них чек не сформировать."
        try:
            response = requests.get(
                self.config.kkt_url, headers=self._headers(), auth=self._auth(), timeout=CHECK_TIMEOUT
            )
        except requests.RequestException as exc:
            return False, _network_error(exc)
        if response.status_code in (401, 403):
            return False, "Касса отклонила доступ: проверьте токен (или логин с паролем)."
        if response.status_code >= 500:
            return False, f"Касса ответила ошибкой {response.status_code}. Попробуйте позже."
        if response.status_code >= 400:
            return True, "Связь с кассой есть (сервис ответил на проверку)."
        return True, "Связь с кассой есть, доступ принят."

    def send(self, receipt: dict[str, Any]) -> ReceiptResult:
        payload = {
            "test": bool(self.config.kkt_test_mode),
            "organization": {
                "name": self.config.org_name,
                "inn": self.config.org_inn,
                "address": self.config.org_address,
                "tax_system": self.config.tax_system,
            },
            "receipt": receipt,
        }
        try:
            response = requests.post(
                self.config.kkt_url,
                json=payload,
                headers=self._headers(),
                auth=self._auth(),
                timeout=SEND_TIMEOUT,
            )
        except requests.RequestException as exc:
            return ReceiptResult(ok=False, error=_network_error(exc))

        text = (response.text or "")[:500]
        if response.status_code in (401, 403):
            return ReceiptResult(ok=False, error="Касса отклонила доступ: проверьте токен.", raw={"body": text})
        if response.status_code >= 400:
            return ReceiptResult(ok=False, error=f"Касса ответила {response.status_code}", raw={"body": text})
        try:
            data = response.json()
        except ValueError:
            return ReceiptResult(ok=True, raw={"body": text})
        if isinstance(data, dict) and data.get("error"):
            return ReceiptResult(ok=False, error=str(data["error"])[:300], raw=data)
        return ReceiptResult(
            ok=True,
            fiscal_sign=_extract(data, "fiscal_sign", "fd", "fiscal_document_number"),
            provider_receipt_id=_extract(data, "id", "receipt_id", "uuid"),
            raw=data,
        )


PROVIDER_CLASSES = {
    "offline": OfflineProvider,
    "atol": AtolOnlineProvider,
    "yookassa": YooKassaProvider,
    "generic": CloudKktProvider,
}


def get_provider(config: PaymentSettings) -> BaseProvider:
    """Провайдер по настройкам: без интеграции, АТОЛ Онлайн, ЮKassa или универсальный."""
    if config.payment_mode == "offline":
        return OfflineProvider(config)
    return PROVIDER_CLASSES.get(config.kkt_provider, CloudKktProvider)(config)
