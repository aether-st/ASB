"""Товары, закупки и подсказки по штрихкоду."""

from __future__ import annotations

import json
import logging
import re

import requests

from ..extensions import db
from ..models import CashTx, OrderItem, Product
from ..security import record_audit
from ..validation import MAX_ID, ValidationError, parse_int, parse_money, parse_str
from .finance import account_by_name

log = logging.getLogger("asb.products")

BARCODE_RE = re.compile(r"^[0-9A-Za-z._-]{1,50}$")
# Только цифры: закрывает SSRF/подстановку пути в URL openfoodfacts (semgrep ssrf-requests).
LOOKUP_CODE_RE = re.compile(r"^[0-9]{6,14}$")
LOOKUP_URL = "https://world.openfoodfacts.org/api/v2/product/{code}.json"


def _clean_barcode(raw: object) -> str | None:
    code = parse_str(raw, "штрихкод", max_len=50)
    if not code:
        return None
    if not BARCODE_RE.match(code):
        raise ValidationError("штрихкод: допустимы цифры, латиница, «-», «_» и «.»")
    return code


def barcode_exists(code: str | None, exclude_id: int | None = None) -> bool:
    if not code:
        return False
    query = Product.query.filter_by(barcode=code)
    if exclude_id:
        query = query.filter(Product.id != exclude_id)
    return query.first() is not None


def list_products(is_director: bool) -> list[dict]:
    rows = Product.query.order_by(Product.name).all()
    return [p.as_dict(with_cost=is_director) for p in rows]


def by_barcode(code: str) -> dict | None:
    code = parse_str(code, "штрихкод", max_len=50)
    product = Product.query.filter_by(barcode=code).first()
    if not product:
        return None
    return {"found": True, "id": product.id, "name": product.name, "price": product.price, "stock": product.stock}


def create_product(payload: dict) -> Product:
    name = parse_str(payload.get("name"), "название", required=True, max_len=200)
    category = parse_str(payload.get("category"), "категория", max_len=100)
    barcode = _clean_barcode(payload.get("barcode"))
    if barcode_exists(barcode):
        raise ValidationError("штрихкод занят")
    product = Product(
        name=name,
        category=category,
        barcode=barcode,
        price=parse_money(payload.get("price"), "цена", max_value=10_000_000),
        cost=parse_money(payload.get("cost"), "закупка", max_value=10_000_000),
        stock=parse_int(payload.get("stock") or 0, "остаток", min_value=0),
    )
    db.session.add(product)
    db.session.commit()
    record_audit("product_create", entity="product", entity_id=product.id,
                 details=f"{product.name}: цена {product.price:g}, закупка {product.cost:g}, остаток {product.stock}")
    log.info("Добавлен товар: %s (остаток: %s)", product.name, product.stock)
    return product


def update_product(product_id: int, payload: dict) -> Product:
    product = Product.query.get_or_404(product_id)
    before = {
        "name": product.name,
        "category": product.category,
        "barcode": product.barcode,
        "price": product.price,
        "cost": product.cost,
        "stock": product.stock,
    }
    if "name" in payload:
        product.name = parse_str(payload["name"], "название", required=True, max_len=200)
    if "category" in payload:
        product.category = parse_str(payload["category"], "категория", max_len=100)
    if "barcode" in payload:
        code = _clean_barcode(payload["barcode"])
        if barcode_exists(code, exclude_id=product_id):
            raise ValidationError("штрихкод занят")
        product.barcode = code
    if "price" in payload:
        product.price = parse_money(payload["price"], "цена", max_value=10_000_000)
    if "cost" in payload:
        product.cost = parse_money(payload["cost"], "закупка", max_value=10_000_000)
    if "stock" in payload:
        product.stock = parse_int(payload["stock"], "остаток", min_value=0)
    db.session.commit()

    after = {
        "name": product.name,
        "category": product.category,
        "barcode": product.barcode,
        "price": product.price,
        "cost": product.cost,
        "stock": product.stock,
    }
    changes = {key: [before[key], after[key]] for key in before if before[key] != after[key]}
    if changes:
        record_audit("product_update", entity="product", entity_id=product.id,
                     details=json.dumps(changes, ensure_ascii=False))
    log.info("Изменён товар: %s", product.name)
    return product


def delete_product(product_id: int) -> str:
    product = Product.query.get_or_404(product_id)
    if OrderItem.query.filter_by(product_id=product_id).first():
        raise ValidationError("Товар продавался, нельзя удалить")
    name = product.name
    db.session.delete(product)
    db.session.commit()
    record_audit("product_delete", entity="product", entity_id=product_id, details=name)
    log.info("Удалён товар: %s", name)
    return name


def purchase(payload: dict) -> dict:
    """Приход товара. Деньги списываются только если указана закупочная цена."""
    product_id = parse_int(payload.get("product_id"), "товар", min_value=1, max_value=MAX_ID)
    product = Product.query.get(product_id)
    if not product:
        raise ValidationError("товар не найден")
    qty = parse_int(payload.get("qty"), "количество", min_value=1)
    cost = parse_money(payload.get("cost"), "закупка", max_value=10_000_000)
    account = account_by_name(parse_str(payload.get("account") or "cash", "счёт", max_len=30))
    if not account:
        raise ValidationError("счёт не найден")

    product.stock += qty
    if cost > 0:
        product.cost = cost
    total = round(qty * cost, 2)
    if total > 0:
        db.session.add(
            CashTx(
                account_id=account.id,
                type="out",
                amount=total,
                category="закупка товара",
                note=f"приход: {product.name} ×{qty}",
            )
        )
    db.session.commit()
    record_audit("purchase", entity="product", entity_id=product.id,
                 details=f"{product.name} ×{qty} на {total:g} ₽")
    log.info("Закупка: %s x%s на сумму %s", product.name, qty, total)
    return {"ok": True, "stock": product.stock, "total": total}


def lookup_name(code: str) -> dict:
    """Подсказка названия по штрихкоду (внешний справочник). Только цифровой код."""
    code = parse_str(code, "штрихкод", max_len=14)
    if not LOOKUP_CODE_RE.match(code):
        return {"found": False, "name": ""}
    try:
        response = requests.get(
            LOOKUP_URL.format(code=code),
            headers={"User-Agent": "ASB/1.0"},
            timeout=6,
        )
        data = response.json()
        if data.get("status") == 1:
            product = data.get("product", {})
            name = product.get("product_name_ru") or product.get("product_name") or product.get("generic_name") or ""
            brand = (product.get("brands") or "").split(",")[0]
            return {"found": True, "name": f"{brand} {name}".strip()}
    except Exception as exc:
        log.info("Подсказка по штрихкоду %s недоступна: %s", code, exc)
    return {"found": False, "name": ""}
