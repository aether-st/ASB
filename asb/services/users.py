"""Пользователи приложения: хранение в users.json (совместимо с прежним форматом)."""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from werkzeug.security import generate_password_hash

log = logging.getLogger("asb.users")

_lock = threading.Lock()
ROLES = ("director", "staff")
# Встроенный директор нужен для «первого входа»: его роль менять нельзя,
# иначе можно остаться без аккаунта с полными правами.
PROTECTED_USER = "director"
DIRECTORS_REQUIRED = 1

# Кеш users.json по (путь, mtime, размер): файл читается только когда изменился.
_cache: dict[str, tuple[tuple, dict]] = {}


def _cache_key(path: Path) -> tuple:
    stat = path.stat()
    return (str(path), stat.st_mtime_ns, stat.st_size)


def load_users(settings) -> dict:
    path: Path = settings.users_file
    if not path.exists():
        return {"users": []}
    try:
        key = _cache_key(path)
    except OSError:
        return {"users": []}
    cached = _cache.get("users")
    if cached and cached[0] == key:
        return cached[1]
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        log.error("Не удалось прочитать %s: %s", path, exc)
        return {"users": []}
    if not isinstance(data, dict) or not isinstance(data.get("users"), list):
        log.error("%s повреждён — считаю список пустым", path)
        return {"users": []}
    _cache["users"] = (key, data)
    return data


def save_users(settings, data: dict) -> None:
    path: Path = settings.users_file
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    try:
        path.chmod(0o600)
    except OSError:  # pragma: no cover - Windows
        pass


def find_user(settings, username: str) -> dict | None:
    username = (username or "").strip()
    return next((u for u in load_users(settings)["users"] if u.get("username") == username), None)


def list_users(settings) -> list[dict]:
    return [{"username": u.get("username", ""), "role": u.get("role", "staff")} for u in load_users(settings)["users"]]


def create_user(settings, username: str, password: str, role: str) -> dict:
    """Создать пользователя. Роль проверяется и нормализуется вызывающим кодом."""
    data = load_users(settings)
    if find_user(settings, username):
        raise ValueError("такой логин уже есть")
    data["users"].append(
        {
            "username": username,
            "password_hash": generate_password_hash(password),
            "role": role if role in ROLES else "staff",
        }
    )
    save_users(settings, data)
    return {"username": username, "role": role}


def delete_user(settings, username: str) -> bool:
    if username == "director":
        raise ValueError("нельзя удалить главного")
    data = load_users(settings)
    before = len(data["users"])
    data["users"] = [u for u in data["users"] if u.get("username") != username]
    if len(data["users"]) == before:
        return False
    save_users(settings, data)
    return True


def _directors(data: dict) -> list[str]:
    return [u.get("username", "") for u in data["users"] if u.get("role") == "director"]


def change_role(settings, username: str, role: str) -> dict:
    """Сменить роль существующего пользователя.

    Защита от «остаться без директора»: встроенного ``director`` менять нельзя,
    а последнего директора нельзя понизить до продавца.
    """
    username = (username or "").strip()
    role = (role or "").strip()
    if role not in ROLES:
        raise ValueError("недопустимая роль")
    if username == PROTECTED_USER and role != "director":
        raise ValueError("нельзя менять роль главного директора")
    data = load_users(settings)
    user = next((u for u in data["users"] if u.get("username") == username), None)
    if user is None:
        raise LookupError("пользователь не найден")
    if user.get("role") == role:
        return {"username": username, "role": role, "changed": False}
    if user.get("role") == "director" and len(_directors(data)) <= DIRECTORS_REQUIRED:
        raise ValueError("в системе должен остаться хотя бы один директор")
    user["role"] = role
    save_users(settings, data)
    return {"username": username, "role": role, "changed": True}


def set_password(settings, username: str, password: str) -> None:
    """Задать новый пароль пользователю (нужно для восстановления доступа)."""
    if not password or len(password) < 4:
        raise ValueError("пароль слишком короткий (минимум 4 символа)")
    data = load_users(settings)
    user = next((u for u in data["users"] if u.get("username") == username), None)
    if user is None:
        raise LookupError("пользователь не найден")
    user["password_hash"] = generate_password_hash(password)
    save_users(settings, data)
