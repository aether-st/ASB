"""Доступ, ограничение попыток входа, защитные заголовки и журнал действий."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from functools import wraps
from typing import Callable

from flask import current_app, jsonify, redirect, request, session, url_for

log = logging.getLogger("asb.security")


class LoginRateLimiter:
    """Ограничение попыток входа.

    Ключ — пара (IP, логин), поэтому пять неверных паролей одного пользователя больше
    не блокируют всех остальных (на localhost у всех один IP). Дополнительно ведётся
    счётчик по IP для регистрации, чтобы не спамили аккаунтами.
    """

    def __init__(self, max_tries: int = 5, lock_minutes: int = 15) -> None:
        self.max_tries = max(1, max_tries)
        self.lock_time = timedelta(minutes=max(1, lock_minutes))
        self._attempts: dict[str, list] = {}
        self._lock = threading.Lock()

    def _key(self, scope: str, ident: str) -> str:
        return f"{scope}:{ident}"

    def check(self, ident: str, scope: str = "login") -> tuple[bool, int]:
        """Вернуть (можно_ли_пробовать, секунд_до_разблокировки)."""
        key = self._key(scope, ident)
        with self._lock:
            entry = self._attempts.get(key)
            if not entry:
                return True, 0
            count, last = entry
            if count < self.max_tries:
                return True, 0
            left = self.lock_time - (datetime.now() - last)
            if left.total_seconds() <= 0:
                self._attempts.pop(key, None)
                return True, 0
            return False, int(left.total_seconds())

    def fail(self, ident: str, scope: str = "login") -> None:
        key = self._key(scope, ident)
        with self._lock:
            count = self._attempts.get(key, [0, None])[0]
            self._attempts[key] = [count + 1, datetime.now()]

    def reset(self, ident: str, scope: str = "login") -> None:
        with self._lock:
            self._attempts.pop(self._key(scope, ident), None)

    def clear(self) -> None:
        with self._lock:
            self._attempts.clear()


def client_ip() -> str:
    return (request.remote_addr or "?").strip()


def limiter(name: str = "login") -> LoginRateLimiter:
    """Ограничитель попыток: 'login' — вход, 'register' — создание аккаунтов."""
    key = "asb_limiter" if name == "login" else f"asb_limiter_{name}"
    service = current_app.extensions.get(key)
    if service is None:  # pragma: no cover - подстраховка для нестандартной инициализации
        service = LoginRateLimiter()
        current_app.extensions[key] = service
    return service


def login_key(username: str) -> str:
    return f"{client_ip()}|{username.lower()[:50]}"


def _license_gate():
    """Сервис лицензии (пробный период/активация), зарегистрированный в фабрике."""
    return current_app.extensions["asb_license"]


def _session_user(username: str) -> dict | None:
    """Актуальная запись пользователя из users.json (для проверки сессии)."""
    from .runtime import settings
    from .services import users as users_service

    return users_service.find_user(settings(), username)


def login_required(view: Callable) -> Callable:
    @wraps(view)
    def wrapper(*args, **kwargs):
        license_service = _license_gate()
        if not license_service.is_usable():
            if request.path.startswith("/api/"):
                return jsonify({"error": "Пробный период истек"}), 402
            return redirect(url_for("licensing.activate_page"))
        username = session.get("user_id")
        if not username:
            if request.path.startswith("/api/"):
                return jsonify({"error": "не авторизован"}), 401
            return redirect(url_for("auth.login_page"))

        # Пользователь мог быть удалён или его роль изменена директором — сессия
        # не должна переживать это (иначе удалённый сотрудник работал бы до истечения cookie).
        user = _session_user(str(username))
        if user is None:
            session.clear()
            log.info("Сессия пользователя %s закрыта: учётной записи больше нет", username)
            if request.path.startswith("/api/"):
                return jsonify({"error": "не авторизован"}), 401
            return redirect(url_for("auth.login_page"))
        if user.get("role") != session.get("role"):
            session["role"] = user.get("role", "staff")
        return view(*args, **kwargs)

    return wrapper


def director_required(view: Callable) -> Callable:
    @wraps(view)
    def wrapper(*args, **kwargs):
        if session.get("role") != "director":
            if request.path.startswith("/api/"):
                return jsonify({"error": "нет прав"}), 403
            return redirect(url_for("pages.dashboard"))
        return view(*args, **kwargs)

    return wrapper


def record_audit(action: str, *, entity: str = "", entity_id: str | int = "", details: str = "") -> None:
    """Записать действие в журнал. Никогда не ломает основной запрос."""
    try:
        from .extensions import db
        from .models import AuditLog

        entry = AuditLog(
            username=str(session.get("user_id", ""))[:50],
            action=action[:50],
            entity=entity[:50],
            entity_id=str(entity_id)[:50],
            details=details[:1000],
            ip=client_ip()[:64],
        )
        db.session.add(entry)
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        log.warning("Не удалось записать действие %s в журнал: %s", action, exc)


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=(self)",
    "Cross-Origin-Opener-Policy": "same-origin",
}

# В шаблонах остались inline-обработчики (onclick=...), поэтому 'unsafe-inline' для
# script-src пока необходим; защита от XSS обеспечена экранированием данных в шаблонах.
# Отдельно запрещены внешние источники скриптов — html5-qrcode теперь лежит локально.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "media-src 'self' blob:; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


def register_security(app) -> None:
    """Подключить заголовки безопасности и запрет кеширования для API."""

    @app.after_request
    def _apply_headers(response):  # pragma: no cover - через тест-клиент тоже работает
        for header, value in SECURITY_HEADERS.items():
            response.headers.setdefault(header, value)
        response.headers.setdefault("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        if request.path.startswith("/api/") or request.path.startswith("/receipt/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


def uptime_seconds(started_at: float | None = None) -> float:
    return time.monotonic() - (started_at if started_at is not None else 0.0)
