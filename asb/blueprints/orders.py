"""API заказов и сводок."""

from __future__ import annotations

import logging

from flask import Blueprint, jsonify, session

from ..runtime import is_director, json_body
from ..security import login_required
from ..services import sales as sales_service
from ..validation import parse_path_id

log = logging.getLogger("asb.api.orders")
bp = Blueprint("orders", __name__)


@bp.route("/api/orders")
@login_required
def api_orders():
    return jsonify(sales_service.list_orders(is_director()))


@bp.route("/api/orders", methods=["POST"])
@login_required
def api_order_add():
    payload = json_body()
    order = sales_service.create_order(payload, str(session.get("user_id", "unknown")))
    return jsonify({"ok": True, "id": order.id, "total": order.total})


@bp.route("/api/orders/<int:oid>/status", methods=["PUT"])
@login_required
def api_order_status(oid: int):
    payload = json_body()
    sales_service.set_status(
        parse_path_id(oid),
        payload.get("status"),
        is_director=is_director(),
        username=str(session.get("user_id", "")),
    )
    return jsonify({"ok": True})


@bp.route("/api/today")
@login_required
def api_today():
    return jsonify(sales_service.today(is_director()))


@bp.route("/api/stats")
@login_required
def api_stats():
    return jsonify(sales_service.stats(is_director()))
