"""Вход, регистрация, выход."""

from __future__ import annotations

import logging

from flask import Blueprint, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from ..runtime import license_service, settings
from ..security import client_ip, limiter, login_key, record_audit
from ..services import users as users_service
from ..validation import ValidationError, parse_str

log = logging.getLogger("asb.auth")
bp = Blueprint("auth", __name__)

MIN_PASSWORD_LEN = 4


@bp.route("/login")
def login_page():
    if not license_service().is_usable():
        return redirect(url_for("licensing.activate_page"))
    if "user_id" in session:
        return redirect(url_for("pages.dashboard"))
    return render_template("login.html")


@bp.route("/register")
def register_page():
    if not license_service().is_usable():
        return redirect(url_for("licensing.activate_page"))
    if "user_id" in session and session.get("role") != "director":
        return redirect(url_for("pages.dashboard"))
    if "user_id" not in session and not settings().allow_self_registration:
        return redirect(url_for("auth.login_page"))
    return render_template("register.html", director_mode=session.get("role") == "director")


@bp.route("/api/auth/login", methods=["POST"])
def do_login():
    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username") or "").strip()
    password = payload.get("password") or ""

    key = login_key(username)
    allowed, seconds_left = limiter().check(key)
    if not allowed:
        log.warning("Слишком много попыток входа: %s (%s)", username or "-", client_ip())
        return jsonify({"error": "слишком много попыток", "retry_after": seconds_left}), 429

    user = users_service.find_user(settings(), username)
    if not user or not check_password_hash(str(user.get("password_hash", "")), password):
        limiter().fail(key)
        log.warning("Неудачный вход: %s (%s)", username or "-", client_ip())
        return jsonify({"error": "неверный логин или пароль"}), 401

    limiter().reset(key)
    session.clear()
    session["user_id"] = username
    session["role"] = user.get("role", "staff")
    session.permanent = True
    record_audit("login", entity="user", entity_id=username)
    log.info("Вход в систему: %s (роль: %s)", username, session["role"])
    return jsonify({"ok": True})


@bp.route("/api/auth/register", methods=["POST"])
def do_register():
    payload = request.get_json(silent=True) or {}
    password = payload.get("password") or ""
    requested_role = str(payload.get("role") or "staff").strip()
    creator_is_director = session.get("role") == "director"

    if "user_id" not in session:
        if not settings().allow_self_registration:
            return jsonify({"error": "регистрация отключена"}), 403
        reg_limiter = limiter("register")
        allowed, seconds_left = reg_limiter.check(client_ip(), scope="register")
        if not allowed:
            return jsonify({"error": "слишком много попыток", "retry_after": seconds_left}), 429

    try:
        username = parse_str(payload.get("username"), "логин", required=True, max_len=50)
    except ValidationError as exc:
        return jsonify({"error": str(exc)}), 400

    if not password or len(str(password)) < MIN_PASSWORD_LEN:
        return jsonify({"error": "Проверьте логин и пароль (мин. 4 символа)"}), 400
    if users_service.find_user(settings(), username):
        return jsonify({"error": "такой логин уже есть"}), 400

    # Саморегистрация НЕ может создать директора: роль из запроса учитывается
    # только когда пользователя добавляет действующий директор.
    role = requested_role if (creator_is_director and requested_role in users_service.ROLES) else "staff"
    users_service.create_user(settings(), username, str(password), role)
    if "user_id" not in session:
        limiter("register").fail(client_ip(), scope="register")
    record_audit("user_create", entity="user", entity_id=username, details=f"роль {role}")

    if not creator_is_director and "user_id" not in session:
        session.clear()
        session["user_id"] = username
        session["role"] = role
        session.permanent = True
        log.info("Создан новый пользователь: %s (роль: %s)", username, role)
    else:
        log.info("Директор %s добавил пользователя: %s (роль: %s)", session.get("user_id"), username, role)
    return jsonify({"ok": True, "username": username, "role": role})


@bp.route("/logout")
def logout():
    user = session.get("user_id", "unknown")
    record_audit("logout", entity="user", entity_id=str(user))
    session.clear()
    log.info("Выход из системы: %s", user)
    return redirect(url_for("auth.login_page"))
