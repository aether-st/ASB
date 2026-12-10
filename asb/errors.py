"""Единая обработка ошибок: JSON для API, страницы/редиректы для интерфейса."""

from __future__ import annotations

import logging

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException

from .validation import ValidationError

log = logging.getLogger("asb.errors")


def _wants_json() -> bool:
    return request.path.startswith("/api/")


def register_error_handlers(app: Flask) -> None:
    @app.errorhandler(ValidationError)
    def _validation_error(exc: ValidationError):
        log.info("Отклонены данные от %s: %s (%s)", request.remote_addr, exc, request.path)
        if _wants_json():
            return jsonify({"error": str(exc)}), 400
        return jsonify({"error": str(exc)}), 400

    @app.errorhandler(ValueError)
    def _value_error(exc: ValueError):
        log.info("Ошибка значения: %s (%s)", exc, request.path)
        return jsonify({"error": str(exc)}), 400

    @app.errorhandler(PermissionError)
    def _permission_error(exc: PermissionError):
        return jsonify({"error": str(exc) or "нет прав"}), 403

    @app.errorhandler(HTTPException)
    def _http_error(exc: HTTPException):
        if _wants_json():
            return jsonify({"error": exc.description or exc.name}), exc.code or 500
        return exc

    @app.errorhandler(Exception)
    def _unexpected(exc: Exception):  # pragma: no cover - проверяется точечно
        log.exception("Необработанная ошибка на %s: %s", request.path, exc)
        if _wants_json():
            return jsonify({"error": "внутренняя ошибка сервера"}), 500
        return jsonify({"error": "внутренняя ошибка сервера"}), 500
