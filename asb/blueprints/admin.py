"""API управления: пользователи, бэкап и восстановление."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from io import BytesIO

from flask import Blueprint, jsonify, request, send_file

from ..models import AuditLog
from ..runtime import json_body, settings
from ..security import director_required, login_required, record_audit
from ..services import backup as backup_service
from ..services import users as users_service

log = logging.getLogger("asb.api.admin")
bp = Blueprint("admin", __name__)


@bp.route("/api/users")
@login_required
@director_required
def api_users_list():
    return jsonify(users_service.list_users(settings()))


@bp.route("/api/users/<username>", methods=["DELETE"])
@login_required
@director_required
def api_users_delete(username: str):
    if not users_service.delete_user(settings(), username):
        return jsonify({"error": "пользователь не найден"}), 404
    record_audit("user_delete", entity="user", entity_id=username)
    log.info("Удалён пользователь: %s", username)
    return jsonify({"ok": True})


@bp.route("/api/users/<username>/role", methods=["PUT"])
@login_required
@director_required
def api_users_role(username: str):
    """Выдать или снять права директора. Только действующий директор."""
    payload = json_body()
    try:
        result = users_service.change_role(settings(), username, str(payload.get("role") or ""))
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if result["changed"]:
        record_audit("user_role", entity="user", entity_id=username, details=f"роль: {result['role']}")
        log.info("Роль пользователя %s изменена на %s", username, result["role"])
    return jsonify({"ok": True, "role": result["role"]})


@bp.route("/api/users/<username>/password", methods=["PUT"])
@login_required
@director_required
def api_users_password(username: str):
    """Сменить пароль пользователя (директор может помочь сотруднику со входом)."""
    payload = json_body()
    try:
        users_service.set_password(settings(), username, str(payload.get("password") or ""))
    except LookupError as exc:
        return jsonify({"error": str(exc)}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    record_audit("user_password", entity="user", entity_id=username)
    log.info("Пароль пользователя %s изменён директором", username)
    return jsonify({"ok": True})


@bp.route("/api/backup")
@login_required
@director_required
def api_backup():
    buffer = BytesIO(backup_service.export_json_bytes())
    buffer.seek(0)
    record_audit("backup", entity="database", details="скачан JSON-бэкап")
    log.info("Создан JSON бэкап")
    return send_file(
        buffer,
        mimetype="application/json",
        as_attachment=True,
        download_name=f"asb_backup_{datetime.now():%Y-%m-%d}.json",
    )


def _audit_query():
    """Фильтры журнала регистрации (только чтение)."""
    from ..models import AuditLog

    query = AuditLog.query
    action = (request.args.get("action") or "").strip()
    username = (request.args.get("username") or "").strip()
    if action:
        query = query.filter(AuditLog.action == action)
    if username:
        query = query.filter(AuditLog.username == username)
    return query


def _audit_limit() -> int:
    try:
        limit = int(request.args.get("limit", 200))
    except (TypeError, ValueError):
        return 200
    return max(1, min(limit, 1000))


@bp.route("/api/audit")
@login_required
@director_required
def api_audit():
    """Журнал регистрации: кто, когда и что сделал. Только просмотр."""
    from ..models import AuditLog

    rows = (
        _audit_query()
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(_audit_limit())
        .all()
    )
    return jsonify([row.as_dict() for row in rows])


@bp.route("/api/audit/export")
@login_required
@director_required
def api_audit_export():
    """Выгрузка журнала в CSV (для проверок и бухгалтерии)."""
    import csv
    from io import StringIO

    buffer = StringIO()
    buffer.write("\ufeff")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(("дата", "пользователь", "действие", "объект", "id", "детали", "адрес"))
    for row in _audit_query().order_by(AuditLog.created_at.desc()).limit(10_000).all():
        data = row.as_dict()
        writer.writerow(
            (data["created_at"], data["username"], data["action"], data["entity"],
             data["entity_id"], data["details"], data["ip"])
        )
    payload = BytesIO(buffer.getvalue().encode("utf-8"))
    payload.seek(0)
    return send_file(
        payload,
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"asb_journal_{datetime.now():%Y-%m-%d}.csv",
    )


@bp.route("/api/restore", methods=["POST"])
@login_required
@director_required
def api_restore():
    uploaded = request.files.get("file")
    if not uploaded:
        return jsonify({"error": "файл не пришёл"}), 400
    try:
        payload = json.load(uploaded)
    except Exception:
        return jsonify({"error": "невалидный json"}), 400
    backup_service.restore(payload)
    record_audit("restore", entity="database", details="восстановление из JSON")
    log.info("База восстановлена из JSON")
    return jsonify({"ok": True})
