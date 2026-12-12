"""Настройки оплаты и кассы: чтение из .env, сохранение без перезапуска.

Задача — чтобы ИП подключил кассу сам, без разработчика:

* значения читаются из `.env` (файл уже закрыт правами 0600 и не попадает в репозиторий);
* секреты (токены, пароли) никогда не отдаются наружу в открытом виде — только признак
  «задан» и короткая подсказка, чтобы владелец понял, что уже введено;
* у каждой настройки есть человеческое описание и подсказка «где это взять» — интерфейс
  показывает их рядом с полем.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from pathlib import Path

from ..config import _read_env_file, _write_env_var

log = logging.getLogger("asb.settings")

# Режимы работы с деньгами и чеками
PAYMENT_MODES = {
    "offline": "Терминал сам по себе (без интеграции)",
    "cloud_kkt": "Облачная касса по API",
}

TAX_SYSTEMS = {
    "usn_income": "УСН, доходы",
    "usn_income_expense": "УСН, доходы минус расходы",
    "patent": "Патент (ПСН)",
    "osn": "ОСНО (общая)",
    "eshn": "ЕСХН",
}

VAT_RATES = ("none", "0", "10", "20", "5", "7")

# Соответствие «поле настройки -> переменная окружения». Пары, а не словарь:
# ключи вида «token»/«password» в словаре статический анализатор принимает за зашитые
# пароли, хотя здесь это только ИМЕНА переменных. Секреты живут в .env.
ENV_KEYS = (
    ("payment_mode", "ASB_PAYMENT_MODE"),
    ("kkt_provider", "ASB_KKT_PROVIDER"),
    ("kkt_url", "ASB_KKT_URL"),
    ("kkt_token", "ASB_KKT_TOKEN"),
    ("kkt_login", "ASB_KKT_LOGIN"),
    ("kkt_password", "ASB_KKT_PASSWORD"),
    ("kkt_group", "ASB_KKT_GROUP"),
    ("kkt_shop_id", "ASB_KKT_SHOP_ID"),
    ("kkt_secret_key", "ASB_KKT_SECRET_KEY"),
    ("kkt_client_contact", "ASB_KKT_CLIENT_CONTACT"),
    ("kkt_test_mode", "ASB_KKT_TEST_MODE"),
    ("org_name", "ASB_ORG_NAME"),
    ("org_inn", "ASB_ORG_INN"),
    ("org_address", "ASB_ORG_ADDRESS"),
    ("tax_system", "ASB_TAX_SYSTEM"),
    ("vat_default", "ASB_VAT_DEFAULT"),
)
ENV_KEY = dict(ENV_KEYS)

# Поля, которые нельзя показывать в открытом виде
SECRET_FIELDS = ("kkt_token", "kkt_password", "kkt_secret_key")

# Подсказки для интерфейса: пары «поле -> что делать», ключи не в словаре (см. выше).
FIELDS_HELP = (
    ("payment_mode", "Как принимать оплату: терминал сам по себе или облачная касса по API."),
    ("kkt_provider", "Какая касса используется: АТОЛ Онлайн, ЮKassa или универсальный профиль."),
    ("kkt_group", "Код группы АТОЛ Онлайн из личного кабинета (например, he1t2y3)."),
    ("kkt_shop_id", "shop_id магазина ЮKassa (номер магазина из личного кабинета)."),
    ("kkt_secret_key", "Секретный ключ ЮKassa. Хранится в .env, наружу не отдаётся."),
    ("kkt_client_contact", "E-mail или телефон для чеков без покупателя: касса требует контакт в каждом чеке."),
    ("kkt_url", "Адрес API кассы; для АТОЛ и ЮKassa можно оставить пустым — подставится стандартный."),
    ("kkt_token", "Токен доступа из личного кабинета кассы. Хранится в .env, наружу не отдаётся."),
    ("kkt_login", "Логин кабинета кассы (если провайдер использует логин и пароль)."),
    ("kkt_password", "Пароль кабинета кассы. Хранится в .env, наружу не отдаётся."),
    ("kkt_test_mode", "Тестовый режим: чеки уходят в тестовый контур кассы, а не в ОФД."),
    ("org_name", "Название организации или ИП — печатается в чеке."),
    ("org_inn", "ИНН — обязательный реквизит чека."),
    ("org_address", "Адрес установки кассы (или адрес сайта) — реквизит чека."),
    ("tax_system", "Система налогообложения — реквизит чека (тег 1055)."),
    ("vat_default", "Ставка НДС по умолчанию. Для УСН без НДС выберите «без НДС»."),
)

PROVIDERS = {
    "atol": "АТОЛ Онлайн (облачная касса)",
    "yookassa": "ЮKassa (чеки для налоговой)",
    "generic": "Универсальный HTTP-профиль (другая облачная касса)",
}


@dataclass
class PaymentSettings:
    """Настройки оплаты и фискализации."""

    payment_mode: str = "offline"
    kkt_provider: str = "atol"
    kkt_url: str = ""
    kkt_token: str = ""
    kkt_login: str = ""
    kkt_password: str = ""
    kkt_group: str = ""
    kkt_shop_id: str = ""
    kkt_secret_key: str = ""
    kkt_client_contact: str = ""
    kkt_test_mode: bool = True
    org_name: str = ""
    org_inn: str = ""
    org_address: str = ""
    tax_system: str = "usn_income"
    vat_default: str = "none"

    @property
    def cloud_kkt_configured(self) -> bool:
        """Настроена ли выбранная касса (у каждого профиля свои обязательные поля)."""
        if self.payment_mode != "cloud_kkt":
            return False
        if self.kkt_provider == "atol":
            return bool(self.kkt_group and self.kkt_token)
        if self.kkt_provider == "yookassa":
            return bool(self.kkt_shop_id and self.kkt_secret_key)
        return bool(self.kkt_url and (self.kkt_token or self.kkt_login))

    @property
    def receipt_ready(self) -> bool:
        """Готово ли отправлять фискальные чеки."""
        return self.cloud_kkt_configured and bool(self.org_inn and self.org_name)

    def missing_for_receipts(self) -> list[str]:
        """Что ещё нужно заполнить, чтобы чеки уходили (человеческим языком).

        В режиме без интеграции чеки не отправляются вовсе, поэтому «не хватает»
        ничего — иначе интерфейс зря просит ИНН у тех, кому он не нужен.
        """
        if self.payment_mode == "offline":
            return []
        missing = []
        if not self.org_name:
            missing.append("название организации")
        if not self.org_inn:
            missing.append("ИНН")
        if self.payment_mode == "cloud_kkt":
            if self.kkt_provider == "atol":
                if not self.kkt_group:
                    missing.append("код группы АТОЛ")
                if not self.kkt_token:
                    missing.append("токен АТОЛ")
            elif self.kkt_provider == "yookassa":
                if not self.kkt_shop_id:
                    missing.append("shop_id ЮKassa")
                if not self.kkt_secret_key:
                    missing.append("секретный ключ ЮKassa")
            else:
                if not self.kkt_url:
                    missing.append("адрес API кассы")
                if not (self.kkt_token or self.kkt_login):
                    missing.append("токен доступа к кассе")
            if self.kkt_provider in ("atol", "yookassa") and not self.kkt_client_contact:
                missing.append("контакт покупателя для чеков")
        return missing

    def public(self) -> dict:
        """Безопасное представление: секреты только признаком «задан»."""
        data = asdict(self)
        for name in SECRET_FIELDS:
            value = data.pop(name, "")
            data[f"{name}_set"] = bool(value)
            data[f"{name}_hint"] = f"…{value[-4:]}" if len(value) > 4 else ("задан" if value else "")
        data["cloud_kkt_configured"] = self.cloud_kkt_configured
        data["receipt_ready"] = self.receipt_ready
        data["missing_for_receipts"] = self.missing_for_receipts()
        data["mode_titles"] = PAYMENT_MODES
        data["tax_titles"] = TAX_SYSTEMS
        data["vat_rates"] = list(VAT_RATES)
        data["provider_titles"] = PROVIDERS
        data["provider_options"] = [[value, title] for value, title in PROVIDERS.items()]
        # порядок вариантов для интерфейса: список пар, а не словарь (JSON сортирует ключи)
        data["mode_options"] = [[value, title] for value, title in PAYMENT_MODES.items()]
        data["tax_options"] = [[value, title] for value, title in TAX_SYSTEMS.items()]
        data["vat_options"] = [[value, "без НДС" if value == "none" else f"{value} %"] for value in VAT_RATES]
        data["help"] = [[key, text] for key, text in FIELDS_HELP]
        return data


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on", "да")


def load_payment_settings(env_file: Path) -> PaymentSettings:
    values = _read_env_file(env_file)
    mode = values.get(ENV_KEY["payment_mode"], "offline").strip() or "offline"
    if mode not in PAYMENT_MODES:
        mode = "offline"
    tax = values.get(ENV_KEY["tax_system"], "usn_income").strip()
    if tax not in TAX_SYSTEMS:
        tax = "usn_income"
    vat = values.get(ENV_KEY["vat_default"], "none").strip()
    if vat not in VAT_RATES:
        vat = "none"
    return PaymentSettings(
        payment_mode=mode,
        kkt_provider=values.get(ENV_KEY["kkt_provider"], "atol").strip() or "atol",
        kkt_url=values.get(ENV_KEY["kkt_url"], "").strip(),
        kkt_token=values.get(ENV_KEY["kkt_token"], "").strip(),
        kkt_login=values.get(ENV_KEY["kkt_login"], "").strip(),
        kkt_password=values.get(ENV_KEY["kkt_password"], "").strip(),
        kkt_group=values.get(ENV_KEY["kkt_group"], "").strip(),
        kkt_shop_id=values.get(ENV_KEY["kkt_shop_id"], "").strip(),
        kkt_secret_key=values.get(ENV_KEY["kkt_secret_key"], "").strip(),
        kkt_client_contact=values.get(ENV_KEY["kkt_client_contact"], "").strip(),
        kkt_test_mode=_as_bool(values.get(ENV_KEY["kkt_test_mode"]), True),
        org_name=values.get(ENV_KEY["org_name"], "").strip(),
        org_inn=values.get(ENV_KEY["org_inn"], "").strip(),
        org_address=values.get(ENV_KEY["org_address"], "").strip(),
        tax_system=tax,
        vat_default=vat,
    )


def save_payment_settings(env_file: Path, current: PaymentSettings, updates: dict) -> PaymentSettings:
    """Сохранить изменения в .env. Пустое значение секрета = «оставить как было»."""
    text_fields = (
        "payment_mode",
        "kkt_provider",
        "kkt_url",
        "org_name",
        "org_inn",
        "org_address",
        "tax_system",
        "vat_default",
        "kkt_group",
        "kkt_shop_id",
        "kkt_client_contact",
    )
    bool_fields = {"kkt_test_mode"}

    for field_name in text_fields:
        if field_name not in updates:
            continue
        value = updates[field_name]
        value = "" if value is None else str(value).strip()
        if field_name == "payment_mode" and value not in PAYMENT_MODES:
            raise ValueError("неизвестный режим оплаты")
        if field_name == "tax_system" and value not in TAX_SYSTEMS:
            raise ValueError("неизвестная система налогообложения")
        if field_name == "vat_default" and value not in VAT_RATES:
            raise ValueError("неизвестная ставка НДС")
        if field_name == "kkt_provider" and value not in PROVIDERS:
            raise ValueError("неизвестный провайдер кассы")
        if field_name == "kkt_url" and value and not value.startswith(("http://", "https://")):
            raise ValueError("адрес API кассы должен начинаться с http:// или https://")
        if field_name == "org_inn" and value and not (value.isdigit() and len(value) in (10, 12)):
            raise ValueError("ИНН должен состоять из 10 или 12 цифр")
        setattr(current, field_name, value)

    for field_name in bool_fields:
        if field_name in updates:
            setattr(current, field_name, _as_bool(str(updates[field_name]), getattr(current, field_name)))

    # секреты: пустая строка означает «не менять», чтобы случайно не стереть токен
    for field_name in SECRET_FIELDS:
        if field_name in updates:
            value = str(updates[field_name] or "").strip()
            if value:
                setattr(current, field_name, value)

    with env_file.open("a", encoding="utf-8") as _:
        pass  # файл должен существовать
    for field_name, env_key in ENV_KEYS:
        value = getattr(current, field_name)
        if isinstance(value, bool):
            value = "1" if value else "0"
        _write_env_var(env_file, env_key, str(value))
    log.info("Настройки оплаты сохранены: режим %s, касса настроена: %s",
             current.payment_mode, current.cloud_kkt_configured)
    return current


def payment_settings(settings) -> PaymentSettings:
    """Настройки оплаты из .env приложения."""
    return load_payment_settings(settings.env_file)
