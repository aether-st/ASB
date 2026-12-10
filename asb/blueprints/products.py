"""API товаров, закупок и подсказок по штрихкоду."""

from __future__ import annotations

import logging

from flask import Blueprint, jsonify, request

from ..runtime import is_director
from ..security import director_required, login_required
from ..services import products as products_service

log = logging.getLogger("asb.api.products")
bp = Blueprint("products", __name__)


@bp.route("/api/products")
@login_required
def api_products():
    return jsonify(products_service.list_products(is_director()))


@bp.route("/api/products/barcode/<code>")
@login_required
def api_product_by_barcode(code: str):
    data = products_service.by_barcode(code)
    if not data:
        return jsonify({"found": False}), 404
    return jsonify(data)


@bp.route("/api/lookup/<code>")
@login_required
def api_lookup(code: str):
    return jsonify(products_service.lookup_name(code))


@bp.route("/api/products", methods=["POST"])
@login_required
@director_required
def api_product_add():
    product = products_service.create_product(request.get_json(silent=True) or {})
    return jsonify({"ok": True, "id": product.id})


@bp.route("/api/products/<int:pid>", methods=["PUT"])
@login_required
@director_required
def api_product_edit(pid: int):
    products_service.update_product(pid, request.get_json(silent=True) or {})
    return jsonify({"ok": True})


@bp.route("/api/products/<int:pid>", methods=["DELETE"])
@login_required
@director_required
def api_product_del(pid: int):
    products_service.delete_product(pid)
    return jsonify({"ok": True})


@bp.route("/api/purchase", methods=["POST"])
@login_required
@director_required
def api_purchase():
    return jsonify(products_service.purchase(request.get_json(silent=True) or {}))
