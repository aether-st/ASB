"""API финансов: счёта, проводки, экспорт CSV."""

from __future__ import annotations

import logging
from datetime import datetime
from io import BytesIO

from flask import Blueprint, jsonify, send_file

from ..runtime import json_body
from ..security import director_required, login_required
from ..services import finance as finance_service
from ..validation import parse_path_id

log = logging.getLogger("asb.api.finance")
bp = Blueprint("finance", __name__)


@bp.route("/api/finance/summary")
@login_required
@director_required
def api_finance_summary():
    return jsonify(finance_service.summary())


@bp.route("/api/finance/tx")
@login_required
@director_required
def api_finance_tx():
    return jsonify(finance_service.list_tx())


@bp.route("/api/finance/tx", methods=["POST"])
@login_required
@director_required
def api_finance_tx_add():
    tx = finance_service.add_tx(json_body())
    return jsonify({"ok": True, "id": tx.id})


@bp.route("/api/finance/tx/<int:tid>", methods=["DELETE"])
@login_required
@director_required
def api_finance_tx_del(tid: int):
    finance_service.delete_tx(parse_path_id(tid))
    return jsonify({"ok": True})


@bp.route("/api/finance/export")
@login_required
@director_required
def api_finance_export():
    buffer = BytesIO(finance_service.export_csv().encode("utf-8"))
    buffer.seek(0)
    return send_file(
        buffer,
        mimetype="text/csv",
        as_attachment=True,
        download_name=f"cashbook_{datetime.now():%Y-%m-%d}.csv",
    )
