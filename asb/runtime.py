"""Доступ к настройкам и сервисам приложения внутри запроса."""

from __future__ import annotations

from flask import current_app


def settings():
    return current_app.config["ASB_SETTINGS"]


def license_service():
    from .services.licensing import LicenseService

    service = current_app.extensions.get("asb_license")
    if service is None:  # pragma: no cover - защита от неверной инициализации
        service = LicenseService(settings())
        current_app.extensions["asb_license"] = service
    return service


def is_director() -> bool:
    from flask import session

    return session.get("role") == "director"


def json_body() -> dict:
    """Тело запроса как объект JSON.

    Не-объект (строка, список, число) превращается в пустой словарь: дальше сработает
    обычная валидация с понятным 400, а не AttributeError и 500 (найдено фаззингом).
    """
    from flask import request

    payload = request.get_json(silent=True)
    return payload if isinstance(payload, dict) else {}
