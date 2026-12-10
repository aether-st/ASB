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


def load_users(settings) -> dict:
    path: Path = settings.users_file
    if not path.exists():
        return {"users": []}
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        log.error("Не удалось прочитать %s: %s", path, exc)
        return {"users": []}
    if not isinstance(data, dict) or not isinstance(data.get("users"), list):
        log.error("%s повреждён — считаю список пустым", path)
        return {"users": []}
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
