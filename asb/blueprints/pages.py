"""Страницы интерфейса (шаблоны не менялись — UI 1:1)."""

from __future__ import annotations

from flask import Blueprint, abort, render_template, session

from ..models import Order
from ..runtime import is_director, license_service
from ..security import director_required, login_required, record_audit
from ..validation import parse_path_id

bp = Blueprint("pages", __name__)


@bp.route("/")
@login_required
def dashboard():
    return render_template("dashboard.html", page="dashboard")


@bp.route("/sale")
@login_required
def sale_page():
    return render_template("sale.html", page="sale")


@bp.route("/products")
@login_required
def products_page():
    return render_template("products.html", page="products")


@bp.route("/orders")
@login_required
def orders_page():
    return render_template("orders.html", page="orders")


@bp.route("/finance")
@login_required
@director_required
def finance_page():
    return render_template("finance.html", page="finance")


@bp.route("/admin")
@login_required
@director_required
def admin_page():
    return render_template("admin.html", page="admin")


@bp.route("/receipt/<int:order_id>")
@login_required
def receipt_page(order_id: int):
    """Чек заказа. Продавец видит только свои чеки, директор — любые (аудит: был IDOR)."""
    order = Order.query.get_or_404(parse_path_id(order_id))
    if not is_director() and (order.created_by or "") != str(session.get("user_id", "")):
        record_audit("receipt_denied", entity="order", entity_id=order_id, details="чужой чек")
        abort(403)
    return render_template("receipt.html", order=order)


@bp.route("/healthz")
def healthz():
    """Простой признак жизни для сборки и сопровождения (в UI не отображается)."""
    from .. import __version__

    state = license_service().state()
    return {
        "ok": True,
        "version": __version__,
        "activated": bool(state["activated"]),
        "trial": bool(state["trial_active"]),
        "role": "director" if is_director() else None,
    }
