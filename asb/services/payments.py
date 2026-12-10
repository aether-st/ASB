"""Провайдеры оплаты и фискальных чеков.

Идея: ИП подключает кассу сам, поэтому у провайдера есть всего три обязанности —
проверить связь, отправить чек, объяснить ошибку человеческим языком. Всё остальное
(очередь, повторы, журнал) живёт в `asb/services/receipts.py`.

Сейчас поддержаны:

* ``offline`` — терминал работает сам по себе. Ничего настраивать не нужно, чеки в ОФД
  приложение не отправляет (у предпринимателя своя ККМ или облачная касса провайдера);
* ``generic`` — универсальный HTTP-профиль облачной кассы: адрес API и токен из личного
  кабинета. Под него подключаются облачные кассы, у которых есть REST-приём чеков;
  под конкретного провайдера профиль уточняется без изменения интерфейса и очереди.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import requests

from .payment_settings import PaymentSettings

log = logging.getLogger("asb.payments")

CHECK_TIMEOUT = 8
SEND_TIMEOUT = 15


class PaymentError(Exception):
    """Ошибка оплаты/фискализации с текстом, который можно показать пользователю."""


@dataclass
class ReceiptResult:
    ok: bool
    fiscal_sign: str = ""
    provider_receipt_id: str = ""
    error: str = ""
    raw: dict = field(default_factory=dict)


class BaseProvider:
    """Общий интерфейс провайдера."""

    name = "base"
    title = "Провайдер"

    def __init__(self, config: PaymentSettings) -> None:
        self.config = config

    def check(self) -> tuple[bool, str]:
        """Проверить связь и настройки. Возвращает (всё_хорошо, текст_для_пользователя)."""
        raise NotImplementedError

    def send(self, receipt: dict[str, Any]) -> ReceiptResult:
        """Отправить чек. Исключения наружу не выпускаем — только ReceiptResult."""
        raise NotImplementedError


class OfflineProvider(BaseProvider):
    """Терминал сам по себе: приложение только учитывает деньги."""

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


class CloudKktProvider(BaseProvider):
    """Универсальный HTTP-профиль облачной кассы."""

    name = "generic"
    title = "Облачная касса (API)"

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
            return False, f"Касса не отвечает ({exc.__class__.__name__}). Проверьте адрес и интернет."
        if response.status_code in (401, 403):
            return False, "Касса отклонила доступ: проверьте токен (или логин с паролем)."
        if response.status_code >= 500:
            return False, f"Касса ответила ошибкой {response.status_code}. Попробуйте позже."
        if response.status_code >= 400:
            # многие кассы не отдают GET на /receipts — это нормально: связь есть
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
            return ReceiptResult(ok=False, error=f"Касса недоступна: {exc.__class__.__name__}")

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

        result = data.get("result") if isinstance(data, dict) else None
        source = result if isinstance(result, dict) else data if isinstance(data, dict) else {}
        fiscal_sign = (
            source.get("fiscal_sign") or source.get("fd") or source.get("fiscal_document_number") or ""
        )
        return ReceiptResult(
            ok=True,
            fiscal_sign=str(fiscal_sign),
            provider_receipt_id=str(source.get("id") or source.get("receipt_id") or source.get("uuid") or ""),
            raw=data if isinstance(data, dict) else {"body": text},
        )


PROVIDER_CLASSES = {
    "offline": OfflineProvider,
    "generic": CloudKktProvider,
}


def get_provider(config: PaymentSettings) -> BaseProvider:
    """Провайдер по настройкам: без интеграции или облачная касса."""
    if config.payment_mode == "offline":
        return OfflineProvider(config)
    return CloudKktProvider(config)
