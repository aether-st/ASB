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
