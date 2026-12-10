# Код на русском: кириллица в строках и докстрингах не является «неоднозначными» символами.
# ruff: noqa: RUF001, RUF002, RUF003, RUF100
"""Выпуск и проверка офлайн-лицензионных токенов ASB (Ed25519).

Формат токена::

    ASB1-<Base32(payload + signature) без padding, группы по 5 символов через дефис>

* ``payload`` — 19 байт big-endian: ``version:u8``, ``plan:u8``, ``key_id:u8``,
  ``expires:u32`` (unix-секунды), ``machine_hash:8`` байт, ``serial:u32``;
* ``signature`` — 64 байта Ed25519 над сырыми 19 байтами payload (не над строкой);
* ``machine_hash == b"\\x00" * 8`` означает «ключ не привязан к компьютеру».

Сетевых вызовов модуль не выполняет. Приватные ключи читаются только из
значений, переданных вызывающим кодом (PEM PKCS8 либо «сырые» 32 байта в
hex/base64).

Модуль совместим с Python 3.9+: вместо появившегося в 3.11 ``datetime.UTC``
используется локальный алиас :data:`UTC`.
"""

from __future__ import annotations

import base64
import binascii
import re
import struct
import sys
from dataclasses import dataclass
from datetime import datetime

try:  # Python 3.11+
    from datetime import UTC
except ImportError:  # pragma: no cover - Python 3.9/3.10: datetime.UTC ещё нет
    from datetime import timedelta, timezone

    UTC = timezone(timedelta(0))

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

TOKEN_PREFIX = "ASB1"  # nosec B105 - это префикс формата токена, не секрет
TOKEN_VERSION = 1
PAYLOAD_LENGTH = 19
SIGNATURE_LENGTH = 64
TOKEN_BODY_LENGTH = PAYLOAD_LENGTH + SIGNATURE_LENGTH
GROUP_SIZE = 5
UNBOUND_MACHINE_HASH = b"\x00" * 8
BASE32_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"

_U32_MAX = 0xFFFFFFFF
_SECONDS_PER_DAY = 86400
_STRIP_RE = re.compile(r"[\s\-_=]+")
_PLAN_KEY_RE = re.compile(r"[^0-9a-zа-я]+")
_HEX_KEY_RE = re.compile(r"[0-9a-fA-F]{64}")

PLAN_DAYS: dict[int, int] = {1: 30, 3: 90, 6: 180, 12: 365, 250: 36500, 255: 36500}
PLAN_NAMES: dict[int, str] = {
    1: "1 месяц",
    3: "3 месяца",
    6: "6 месяцев",
    12: "1 год",
    250: "мастер (dev)",
    255: "бессрочно",
}

_PLAN_ALIAS_SOURCES: dict[str, int] = {
    "month": 1,
    "1": 1,
    "1month": 1,
    "month1": 1,
    "3month": 3,
    "3": 3,
    "quarter": 3,
    "6month": 6,
    "6": 6,
    "halfyear": 6,
    "year": 12,
    "12": 12,
    "12month": 12,
    "annual": 12,
    "master": 250,
    "dev": 250,
    "250": 250,
    "unlimited": 255,
    "infinite": 255,
    "lifetime": 255,
    "forever": 255,
    "255": 255,
}


def _normalize_plan_key(name: str) -> str:
    """Привести название плана к сравнимому виду (без регистра и разделителей)."""
    return _PLAN_KEY_RE.sub("", name.strip().lower().replace("ё", "е"))


PLAN_ALIASES: dict[str, int] = {_normalize_plan_key(key): value for key, value in _PLAN_ALIAS_SOURCES.items()}
PLAN_ALIASES.update({_normalize_plan_key(name): code for code, name in PLAN_NAMES.items()})


class LicenseError(Exception):
    """Ошибка лицензирования: некорректный токен, ключ, срок или привязка."""


def plan_from_name(name: str) -> int:
    """Преобразовать название плана (``month``, ``1 год``, ``бессрочно``) в код плана."""
    if not isinstance(name, str):
        raise LicenseError("Название плана должно быть строкой.")
    key = _normalize_plan_key(name)
    if not key:
        raise LicenseError("Пустое название плана.")
    if key in PLAN_ALIASES:
        return PLAN_ALIASES[key]
    available = ", ".join(sorted(PLAN_ALIASES))
    raise LicenseError(f"Неизвестный план: {name!r}. Доступные названия: {available}.")


def normalize_token(token: str) -> str:
    """Вернуть канонический вид токена.

    Убираются пробелы, дефисы, подчёркивания и символы padding, регистр
    приводится к верхнему, Base32-padding восстанавливается, затем строка
    заново группируется по 5 символов. Любой мусор приводит к ``LicenseError``.
    """
    cleaned = _clean_base32_body(token)
    grouped = "-".join(cleaned[index:index + GROUP_SIZE] for index in range(0, len(cleaned), GROUP_SIZE))
    return f"{TOKEN_PREFIX}-{grouped}"


def _clean_base32_body(token: str) -> str:
    """Проверить токен и вернуть его Base32-тело без префикса, дефисов и padding."""
    if not isinstance(token, str):
        raise LicenseError("Токен должен быть строкой.")
    if not token.strip():
        raise LicenseError("Пустой токен.")
    cleaned = _STRIP_RE.sub("", token).upper()
    cleaned = cleaned.removeprefix(TOKEN_PREFIX)
    if not cleaned:
        raise LicenseError("Токен не содержит данных.")
    invalid = "".join(sorted({symbol for symbol in cleaned if symbol not in BASE32_ALPHABET}))
    if invalid:
        raise LicenseError(f"Недопустимые символы в токене: {invalid}.")
    raw = _decode_base32(cleaned)
    if len(raw) != TOKEN_BODY_LENGTH:
        raise LicenseError(
            f"Неверная длина токена: {len(raw)} байт вместо {TOKEN_BODY_LENGTH}."
        )
    return cleaned


def _decode_base32(body: str) -> bytes:
    """Декодировать Base32-тело, восстановив padding."""
    try:
        return base64.b32decode(body + "=" * ((-len(body)) % 8))
    except (binascii.Error, ValueError) as exc:
        raise LicenseError("Токен повреждён: не удалось декодировать Base32.") from exc


def _token_to_bytes(token: str) -> bytes:
    """Вернуть сырые байты токена (payload + signature)."""
    return _decode_base32(_clean_base32_body(token))


def _as_utc(value: datetime | None) -> datetime:
    """Привести момент времени к UTC; ``None`` означает «сейчас»."""
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True)
class License:
    """Разобранное содержимое лицензионного токена."""

    version: int
    plan: int
    key_id: int
    expires: int
    machine_hash: bytes
    serial: int

    @property
    def expires_at(self) -> datetime:
        """Момент окончания действия в UTC."""
        return datetime.fromtimestamp(self.expires, tz=UTC)

    def is_expired(self, now: datetime | None = None) -> bool:
        """Истёк ли срок действия на момент ``now`` (по умолчанию сейчас)."""
        return _as_utc(now).timestamp() >= self.expires

    @property
    def plan_name(self) -> str:
        """Русское название тарифа."""
        return PLAN_NAMES.get(self.plan, f"неизвестный план ({self.plan})")

    @property
    def bound_to_machine(self) -> bool:
        """Привязан ли ключ к конкретному компьютеру."""
        return self.machine_hash != UNBOUND_MACHINE_HASH

    def matches_machine(self, machine_hash: bytes | None) -> bool:
        """Подходит ли ключ компьютеру с указанным ``machine_hash``.

        Непривязанный ключ подходит любому компьютеру. Для привязанного ключа
        ``None`` означает «проверить нечем» и даёт ``False``.
        """
        if not self.bound_to_machine:
            return True
        if machine_hash is None:
            return False
        return bytes(machine_hash) == self.machine_hash


def issue_token(
    private_key_pem: str | bytes,
    *,
    plan: int | str,
    days: int | None = None,
    key_id: int = 1,
    machine_hash: bytes = UNBOUND_MACHINE_HASH,
    serial: int = 1,
    now: datetime | None = None,
) -> str:
    """Выпустить лицензионный токен.

    :param private_key_pem: приватный ключ Ed25519 — PEM PKCS8 либо 32 сырых байта
        (или их hex/base64-представление).
    :param plan: код плана (``1/3/6/12/250/255``) или его название.
    :param days: срок в днях; по умолчанию берётся из :data:`PLAN_DAYS`.
    :param machine_hash: 8 байт привязки; ``b"\\x00" * 8`` — без привязки.
    :param now: момент выпуска (по умолчанию текущее время UTC).
    :raises LicenseError: при некорректных параметрах или ключе.
    """
    plan_code = plan if isinstance(plan, int) else plan_from_name(plan)
    if plan_code not in PLAN_DAYS:
        raise LicenseError(
            f"Неизвестный код плана: {plan_code}. Доступные коды: {sorted(PLAN_DAYS)}."
        )
    effective_days = PLAN_DAYS[plan_code] if days is None else days
    if not isinstance(effective_days, int) or isinstance(effective_days, bool):
        raise LicenseError("Срок действия (days) должен быть целым числом.")
    if not 0 <= int(key_id) <= 0xFF:
        raise LicenseError("key_id должен находиться в диапазоне 0..255.")
    if not 0 <= int(serial) <= _U32_MAX:
        raise LicenseError("serial должен находиться в диапазоне 0..4294967295.")
    machine_bytes = _coerce_machine_hash(machine_hash)
    expires = int(_as_utc(now).timestamp()) + effective_days * _SECONDS_PER_DAY
    if expires < 0:
        raise LicenseError("Итоговый срок действия оказался в прошлом: проверьте days.")
    if expires > _U32_MAX:
        print(
            "Предупреждение: срок действия выходит за пределы 32-битного формата, "
            f"записано максимальное значение ({_U32_MAX}, 2106-02-07).",
            file=sys.stderr,
        )
        expires = _U32_MAX
    payload = struct.pack(
        ">BBBI8sI",
        TOKEN_VERSION,
        int(plan_code),
        int(key_id),
        int(expires),
        machine_bytes,
        int(serial),
    )
    signature = _load_private_key(private_key_pem).sign(payload)
    body = base64.b32encode(payload + signature).decode("ascii").rstrip("=")
    grouped = "-".join(body[index:index + GROUP_SIZE] for index in range(0, len(body), GROUP_SIZE))
    return f"{TOKEN_PREFIX}-{grouped}"


def verify_token(
    token: str,
    public_keys: dict[int, str | bytes],
    *,
    machine_hash: bytes | None = None,
    now: datetime | None = None,
) -> License:
    """Проверить токен и вернуть разобранную лицензию.

    :param public_keys: словарь ``key_id -> публичный ключ`` (PEM SPKI либо
        32 сырых байта в hex/base64).
    :param machine_hash: 8 байт текущего компьютера. ``None`` означает, что
        привязка не проверяется; для привязанного токена это считается ошибкой
        (безопасное поведение — «не подтверждено, значит нельзя»).
    :param now: момент проверки (по умолчанию текущее время UTC).
    :raises LicenseError: всегда, если токен недействителен.
    """
    if not isinstance(public_keys, dict) or not public_keys:
        raise LicenseError("Не задан ни один публичный ключ для проверки.")
    raw = _token_to_bytes(token)
    payload = raw[:PAYLOAD_LENGTH]
    signature = raw[PAYLOAD_LENGTH:]
    license_obj = _parse_payload(payload)
    if license_obj.key_id not in public_keys:
        raise LicenseError(f"Неизвестный идентификатор ключа: {license_obj.key_id}.")
    public_key = _load_public_key(public_keys[license_obj.key_id])
    try:
        public_key.verify(signature, payload)
    except InvalidSignature as exc:
        raise LicenseError("Подпись токена недействительна.") from exc
    moment = _as_utc(now)
    if license_obj.is_expired(moment):
        raise LicenseError(
            f"Срок действия ключа истёк {license_obj.expires_at.isoformat()}."
        )
    if license_obj.bound_to_machine:
        if machine_hash is None:
            raise LicenseError(
                "Ключ привязан к компьютеру: для проверки нужно передать machine_hash."
            )
        if not license_obj.matches_machine(machine_hash):
            raise LicenseError("Ключ привязан к другому компьютеру.")
    return license_obj


def _parse_payload(payload: bytes) -> License:
    """Разобрать 19 байт payload и проверить версию и код плана."""
    version, plan, key_id, expires, machine_hash, serial = struct.unpack(">BBBI8sI", payload)
    if version != TOKEN_VERSION:
        raise LicenseError(f"Неподдерживаемая версия токена: {version}.")
    if plan not in PLAN_DAYS:
        raise LicenseError(f"Неизвестный код плана в токене: {plan}.")
    return License(
        version=version,
        plan=plan,
        key_id=key_id,
        expires=expires,
        machine_hash=machine_hash,
        serial=serial,
    )


def _coerce_machine_hash(value: bytes | str | None) -> bytes:
    """Привести привязку к ровно 8 байтам."""
    if value is None:
        return UNBOUND_MACHINE_HASH
    if isinstance(value, str):
        try:
            value = bytes.fromhex(value.strip())
        except ValueError as exc:
            raise LicenseError("machine_hash: ожидается 8 байт или 16 hex-символов.") from exc
    if not isinstance(value, (bytes, bytearray)) or len(value) != 8:
        raise LicenseError("machine_hash должен состоять ровно из 8 байт.")
    return bytes(value)


def _looks_like_pem(value: str | bytes) -> bool:
    """Похоже ли значение на PEM-текст (для прочих типов — ``False``)."""
    if isinstance(value, (bytes, bytearray)):
        return b"BEGIN" in value
    if isinstance(value, str):
        return "BEGIN" in value
    return False


def _load_private_key(value: str | bytes) -> Ed25519PrivateKey:
    """Загрузить приватный ключ Ed25519 из PEM PKCS8 или сырых 32 байт."""
    if _looks_like_pem(value):
        data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        try:
            key = serialization.load_pem_private_key(data, password=None)
        except (ValueError, TypeError) as exc:
            raise LicenseError("Не удалось прочитать приватный ключ (PEM PKCS8).") from exc
        if not isinstance(key, Ed25519PrivateKey):
            raise LicenseError("Приватный ключ должен быть Ed25519.")
        return key
    return Ed25519PrivateKey.from_private_bytes(_decode_raw_key(value, role="приватный"))


def _load_public_key(value: str | bytes) -> Ed25519PublicKey:
    """Загрузить публичный ключ Ed25519 из PEM SPKI или сырых 32 байт."""
    if _looks_like_pem(value):
        data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        if b"PRIVATE KEY" in data:
            return _load_private_key(value).public_key()
        try:
            key = serialization.load_pem_public_key(data)
        except (ValueError, TypeError) as exc:
            raise LicenseError("Не удалось прочитать публичный ключ (PEM SPKI).") from exc
        if not isinstance(key, Ed25519PublicKey):
            raise LicenseError("Публичный ключ должен быть Ed25519.")
        return key
    return Ed25519PublicKey.from_public_bytes(_decode_raw_key(value, role="публичный"))


def _decode_raw_key(value: str | bytes, *, role: str) -> bytes:
    """Декодировать «сырой» 32-байтный ключ из bytes/hex/base64."""
    if isinstance(value, (bytes, bytearray)) and len(value) == 32:
        return bytes(value)
    if isinstance(value, (bytes, bytearray)):
        try:
            text = bytes(value).decode("ascii")
        except UnicodeDecodeError as exc:
            raise LicenseError(
                f"Некорректный сырой {role} ключ: ожидается 32 байта, hex или base64."
            ) from exc
    elif isinstance(value, str):
        text = value
    else:
        raise LicenseError(f"Некорректный тип {role} ключа: {type(value).__name__}.")
    text = text.strip()
    if _HEX_KEY_RE.fullmatch(text):
        return bytes.fromhex(text)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            raw = decoder(text + "=" * ((-len(text)) % 4))
        except (binascii.Error, ValueError):
            continue
        if len(raw) == 32:
            return raw
    raise LicenseError(
        f"Некорректный сырой {role} ключ: ожидается 32 байта, hex (64 символа) или base64."
    )
