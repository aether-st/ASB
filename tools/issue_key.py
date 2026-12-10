#!/usr/bin/env python3
# Код на русском: кириллица в строках и докстрингах не является «неоднозначными» символами.
# ruff: noqa: RUF001, RUF002, RUF003, RUF100
"""Выпуск офлайн-лицензионного токена ASB (Ed25519).

Примеры::

    python tools/issue_key.py --private-key master_private.pem --plan year
    python tools/issue_key.py --private-key master_private.pem --plan month \
        --machine CTB3-CWFQ-PLMW-RQSP --serial 42

Привязка считается от короткого кода компьютера (``XXXX-XXXX-XXXX-XXXX``) той же
функцией, что и в приложении — ``asb.licensing.machine.binding_for_code``. Код
клиент видит на экране активации, поэтому полный отпечаток не нужен; если он
передан, код из него выводится автоматически.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from asb.licensing.machine import binding_for_code, code_from_fingerprint  # noqa: E402, RUF100
from asb.licensing.tokens import (  # noqa: E402, RUF100
    PLAN_DAYS,
    PLAN_NAMES,
    UNBOUND_MACHINE_HASH,
    UTC,
    LicenseError,
    issue_token,
    plan_from_name,
    verify_token,
)

FINGERPRINT_RE = re.compile(r"^[0-9a-fA-F]{64}$")
MACHINE_CODE_RE = re.compile(r"^[A-Z2-7]{4}(-[A-Z2-7]{4}){3}$")
MACHINE_CODE_BARE_RE = re.compile(r"^[A-Z2-7]{16}$")
SECONDS_PER_DAY = 86400


def resolve_binding(machine: str, salt: str) -> tuple[bytes, str, str | None]:
    """Разобрать ``--machine`` и вернуть ``(machine_hash, описание, предупреждение)``.

    ``salt`` оставлен для совместимости и больше не участвует в привязке: приложение
    считает привязку от короткого кода (см. ``binding_for_code``).
    """
    value = machine.strip()
    if not value:
        return UNBOUND_MACHINE_HASH, "без привязки (работает на любом компьютере)", None
    if FINGERPRINT_RE.match(value):
        code = code_from_fingerprint(value.lower())
        return binding_for_code(code), f"компьютер с кодом {code} (из отпечатка)", None
    code = value.upper()
    if MACHINE_CODE_BARE_RE.match(code):
        code = "-".join(code[index:index + 4] for index in range(0, 16, 4))
    if MACHINE_CODE_RE.match(code):
        return binding_for_code(code), f"компьютер с кодом {code}", None
    raise LicenseError(
        "Не удалось разобрать --machine: ожидается 64-символьный hex-отпечаток "
        "или код компьютера вида XXXX-XXXX-XXXX-XXXX (виден на экране активации)."
    )


def _parse_iso(value: str) -> datetime:
    """Разобрать ISO 8601 (с поддержкой суффикса ``Z``)."""
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"не удалось разобрать дату {value!r}: ожидается ISO 8601"
        ) from exc


def _parse_plan(value: str) -> int:
    """Разобрать название тарифа в код плана."""
    try:
        return plan_from_name(value)
    except LicenseError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _as_utc(value: datetime | None) -> datetime:
    """Привести момент времени к UTC; ``None`` означает «сейчас»."""
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _read_key(path_text: str) -> str | bytes:
    """Прочитать файл ключа (текст или сырые байты)."""
    path = Path(path_text).expanduser()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise LicenseError(f"не удалось прочитать ключ {path}: {exc}") from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw


def build_parser() -> argparse.ArgumentParser:
    """Собрать парсер аргументов командной строки."""
    parser = argparse.ArgumentParser(
        description="Выпустить офлайн-лицензионный токен ASB.",
        epilog="Тарифы: month, 3month, 6month, year, master, unlimited.",
    )
    parser.add_argument("--private-key", required=True, help="Приватный ключ Ed25519 (PEM PKCS8, hex или base64).")
    parser.add_argument("--public-key", help="Публичный ключ для самопроверки выпущенного токена.")
    parser.add_argument("--plan", type=_parse_plan, default=1, help="Тариф (по умолчанию month).")
    parser.add_argument("--machine", default="", help="Код компьютера или отпечаток; пусто — без привязки.")
    parser.add_argument("--days", type=int, help="Переопределить срок действия в днях.")
    parser.add_argument("--serial", type=int, default=1, help="Серийный номер лицензии (по умолчанию 1).")
    parser.add_argument("--key-id", type=int, default=1, help="Идентификатор ключа в приложении (по умолчанию 1).")
    parser.add_argument("--salt", default="", help="Соль привязки; должна совпадать с приложением.")
    parser.add_argument("--now", type=_parse_iso, help="Момент выпуска в формате ISO 8601 (по умолчанию сейчас).")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Выпустить токен, напечатать его и (при необходимости) проверить."""
    args = build_parser().parse_args(argv)
    try:
        private_key = _read_key(args.private_key)
        machine_hash, binding_text, warning = resolve_binding(args.machine, args.salt)
        days = PLAN_DAYS[args.plan] if args.days is None else args.days
        issued_at = _as_utc(args.now)
        expires = int(issued_at.timestamp()) + days * SECONDS_PER_DAY
        token = issue_token(
            private_key,
            plan=args.plan,
            days=days,
            key_id=args.key_id,
            machine_hash=machine_hash,
            serial=args.serial,
            now=issued_at,
        )
        self_check: str | None = None
        if args.public_key:
            public_key = _read_key(args.public_key)
            checked = verify_token(
                token,
                {args.key_id: public_key},
                machine_hash=None if machine_hash == UNBOUND_MACHINE_HASH else machine_hash,
                now=issued_at,
            )
            problems = []
            if checked.plan != args.plan:
                problems.append(f"план {checked.plan} != {args.plan}")
            if checked.expires != min(expires, 0xFFFFFFFF):
                problems.append(f"срок {checked.expires} != {expires}")
            if checked.serial != args.serial:
                problems.append(f"serial {checked.serial} != {args.serial}")
            if checked.key_id != args.key_id:
                problems.append(f"key_id {checked.key_id} != {args.key_id}")
            if checked.machine_hash != machine_hash:
                problems.append("привязка не совпала")
            if problems:
                print("Ошибка самопроверки: " + "; ".join(problems), file=sys.stderr)
                return 1
            self_check = "Самопроверка публичным ключом: успешно."
    except LicenseError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    expires_at = datetime.fromtimestamp(min(expires, 0xFFFFFFFF), tz=UTC)
    print(f"Токен: {token}")
    print(f"План: {PLAN_NAMES.get(args.plan, args.plan)} (код {args.plan}, {days} дней)")
    print(f"Срок: до {expires_at.isoformat()} (UTC)")
    print(f"key_id: {args.key_id}, serial: {args.serial}")
    print(f"Привязка: {binding_text}")
    if warning:
        print(f"Предупреждение: {warning}", file=sys.stderr)
    if self_check:
        print(self_check)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
