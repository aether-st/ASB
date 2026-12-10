#!/usr/bin/env python3
# Код на русском: кириллица в строках и докстрингах не является «неоднозначными» символами.
# ruff: noqa: RUF001, RUF002, RUF003, RUF100
"""Генерация мастер-пары ключей Ed25519 для офлайн-лицензий ASB.

Скрипт создаёт ``master_private.pem`` (PKCS8, права 0600) и ``master_public.pem``
(SubjectPublicKeyInfo). Приватный ключ никогда не коммитится в репозиторий:
файлы ``*.pem`` уже перечислены в ``.gitignore``.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives import serialization  # noqa: E402, RUF100
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402, RUF100

DEFAULT_KEY_ID = 1
PRIVATE_KEY_NAME = "master_private.pem"
PUBLIC_KEY_NAME = "master_public.pem"


def build_parser() -> argparse.ArgumentParser:
    """Собрать парсер аргументов командной строки."""
    parser = argparse.ArgumentParser(
        description="Сгенерировать мастер-пару Ed25519 для офлайн-лицензий ASB.",
    )
    parser.add_argument(
        "--out-dir",
        default=".",
        help="Папка для ключей (по умолчанию текущая).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Сгенерировать ключи и напечатать их идентификаторы."""
    args = build_parser().parse_args(argv)
    out_dir = Path(args.out_dir).expanduser()
    private_path = out_dir / PRIVATE_KEY_NAME
    public_path = out_dir / PUBLIC_KEY_NAME
    existing = [str(path) for path in (private_path, public_path) if path.exists()]
    if existing:
        print(
            "Ошибка: файлы уже существуют, генерация отменена: " + ", ".join(existing),
            file=sys.stderr,
        )
        return 1
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Ошибка: не удалось создать папку {out_dir}: {exc}", file=sys.stderr)
        return 1
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    raw_hex = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    private_path.write_bytes(private_pem)
    try:
        os.chmod(private_path, 0o600)
    except OSError:
        print("Предупреждение: не удалось выставить права 0600 на приватный ключ.", file=sys.stderr)
    public_path.write_bytes(public_pem)
    print(f"key_id: {DEFAULT_KEY_ID}")
    print(f"Публичный ключ (hex, 32 байта): {raw_hex}")
    print(f"Приватный ключ: {private_path} (права 0600)")
    print(f"Публичный ключ: {public_path}")
    print("ВНИМАНИЕ: НЕ КОММИТЬ приватный ключ master_private.pem в репозиторий!")
    print(
        "Выпуск ключа: python tools/issue_key.py "
        f"--private-key {private_path} --plan month"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
