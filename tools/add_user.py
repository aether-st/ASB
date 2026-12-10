#!/usr/bin/env python3
"""Управление пользователями ASB без запуска приложения.

Зачем: саморегистрация в приложении всегда создаёт «продавца» (это защита от выдачи
себе прав директора), а встроенная учётная запись `director` может быть недоступна —
например, потерян пароль из `.env`. Этот скрипт создаёт и правит учётные записи напрямую.

Примеры:
    python tools/add_user.py --list
    python tools/add_user.py --promote alex                 # выдать права директора
    python tools/add_user.py --promote alex --role staff     # вернуть роль продавца
    python tools/add_user.py --username maria --role director   # создать директора
    python tools/add_user.py --username maria --password 'тайна' # задать пароль
    python tools/add_user.py --reset-director                # новый пароль встроенному director

Каталог данных берётся из --base-dir (по умолчанию — каталог репозитория/сборки).
"""

from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from asb.config import load_settings  # noqa: E402
from asb.services import users as users_service  # noqa: E402
from asb.services.users import PROTECTED_USER, ROLES  # noqa: E402


def _password_from_args(args: argparse.Namespace) -> str:
    return args.password or secrets.token_urlsafe(9)


def _print_users(settings) -> None:
    rows = users_service.list_users(settings)
    if not rows:
        print("Пользователей нет. Запустите приложение — оно создаст director и staff.")
        return
    width = max(len(row["username"]) for row in rows)
    print(f"{'ЛОГИН'.ljust(width)}  РОЛЬ")
    for row in rows:
        mark = "  (встроенный, роль не меняется)" if row["username"] == PROTECTED_USER else ""
        print(f"{row['username'].ljust(width)}  {row['role']}{mark}")


def _create(settings, username: str, role: str, password: str) -> int:
    if users_service.find_user(settings, username):
        print(f"Ошибка: пользователь «{username}» уже есть. Используйте --promote или --password.")
        return 1
    users_service.create_user(settings, username, password, role)
    print(f"Создан пользователь «{username}» с ролью {role}.")
    print(f"Пароль: {password}")
    print("Сохраните пароль и смените его при необходимости.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Пользователи ASB: список, создание, роли, пароли.")
    parser.add_argument(
        "--base-dir",
        default=str(ROOT),
        help="Каталог данных приложения (по умолчанию — рядом со скриптом).",
    )
    parser.add_argument("--list", action="store_true", help="Показать пользователей.")
    parser.add_argument("--username", help="Логин для создания или смены пароля.")
    parser.add_argument("--role", choices=ROLES, default="director", help="Роль при создании (по умолчанию director).")
    parser.add_argument("--password", help="Пароль (если не указан — будет сгенерирован).")
    parser.add_argument("--promote", metavar="ЛОГИН", help="Сменить роль существующего пользователя на --role.")
    parser.add_argument("--reset-director", action="store_true", help="Задать новый пароль встроенному director.")
    args = parser.parse_args()

    settings = load_settings(base_dir=args.base_dir, env_file=Path(args.base_dir) / ".env", persist=False)

    if not settings.users_file.exists() and not args.list:
        print(f"Файл {settings.users_file} не найден. Запустите приложение один раз — оно создаст учётные записи.")
        return 1

    if args.list:
        _print_users(settings)
        return 0

    if args.reset_director:
        password = _password_from_args(args)
        users_service.set_password(settings, PROTECTED_USER, password)
        print(f"Новый пароль пользователя «{PROTECTED_USER}»: {password}")
        print("Сохраните его (он не записывается в .env) и смените при следующем входе.")
        return 0

    if args.promote:
        if args.promote == PROTECTED_USER:
            print("Встроенный director всегда директор — менять нечего.")
            return 0
        try:
            if not users_service.find_user(settings, args.promote):
                # пользователя ещё нет — создаём сразу с нужной ролью
                password = _password_from_args(args)
                users_service.create_user(settings, args.promote, password, args.role)
                print(f"Пользователь «{args.promote}» не найден и создан с ролью {args.role}.")
                print(f"Пароль: {password}")
                return 0
            result = users_service.change_role(settings, args.promote, args.role)
        except (ValueError, LookupError) as exc:
            print(f"Ошибка: {exc}")
            return 1
        if result["changed"]:
            print(f"Пользователю «{args.promote}» назначена роль {args.role}.")
        else:
            print(f"У пользователя «{args.promote}» уже роль {args.role}.")
        return 0

    if args.username:
        if users_service.find_user(settings, args.username):
            if not args.password:
                print(f"Пользователь «{args.username}» уже есть. Для смены пароля укажите --password.")
                return 1
            users_service.set_password(settings, args.username, args.password)
            print(f"Пароль пользователя «{args.username}» изменён.")
            return 0
        return _create(settings, args.username, args.role, _password_from_args(args))

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
