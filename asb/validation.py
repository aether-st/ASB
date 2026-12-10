"""Валидация входных данных: вместо 500-х и «мусорных» значений — понятная 400.

Все парсеры бросают ValidationError с русским текстом, который уходит клиенту
как {"error": "..."} — формат ответа не изменился по сравнению с прежним API.
"""

from __future__ import annotations

import math

MAX_MONEY = 1_000_000_000.0
MAX_QTY = 1_000_000
MAX_ID = 2**31 - 1


class ValidationError(ValueError):
    """Некорректные данные от клиента (HTTP 400)."""


def parse_path_id(value: object, field: str = "id") -> int:
    """Идентификатор из URL.

    Экстремально большие числа (например, ``/api/products/99999999999999999999``)
    раньше доходили до SQLite и роняли запрос переполнением — теперь это 404.
    """
    from werkzeug.exceptions import NotFound

    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise NotFound() from None
    if not 1 <= number <= MAX_ID:
        raise NotFound()
    return number


def parse_str(
    value: object,
    field: str,
    *,
    max_len: int = 200,
    required: bool = False,
    default: str = "",
) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValidationError(f"{field}: ожидается строка")
    text = value.strip()
    if required and not text:
        raise ValidationError(f"{field}: не может быть пустым")
    if len(text) > max_len:
        raise ValidationError(f"{field}: слишком длинное значение (максимум {max_len} символов)")
    return text or default


def parse_money(value: object, field: str, *, min_value: float = 0.0, max_value: float = MAX_MONEY) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, bool):
        raise ValidationError(f"{field}: ожидается число")
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValidationError(f"{field}: ожидается число") from None
    if math.isnan(number) or math.isinf(number):
        raise ValidationError(f"{field}: число некорректно")
    if number < min_value:
        raise ValidationError(f"{field}: не может быть меньше {min_value:g}")
    if number > max_value:
        raise ValidationError(f"{field}: слишком большое значение")
    return round(number, 2)


def parse_int(
    value: object,
    field: str,
    *,
    min_value: int = 0,
    max_value: int = MAX_QTY,
) -> int:
    if isinstance(value, bool) or value is None or value == "":
        raise ValidationError(f"{field}: ожидается целое число")
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValidationError(f"{field}: ожидается целое число") from None
    if number < min_value:
        raise ValidationError(f"{field}: не может быть меньше {min_value}")
    if number > max_value:
        raise ValidationError(f"{field}: слишком большое значение")
    return number


def parse_choice(value: object, field: str, allowed: set[str] | tuple[str, ...]) -> str:
    text = str(value or "").strip()
    if text not in allowed:
        raise ValidationError(f"{field}: недопустимое значение")
    return text


def parse_items(raw: object) -> list[dict]:
    """Позиции заказа: [{"product_id": int, "qty": int}, ...]."""
    if not isinstance(raw, list) or not raw:
        raise ValidationError("неверные данные заказа")
    items: list[dict] = []
    for line in raw:
        if not isinstance(line, dict):
            raise ValidationError("неверные данные заказа")
        product_id = parse_int(line.get("product_id"), "товар", min_value=1, max_value=2**31)
        qty = parse_int(line.get("qty"), "количество", min_value=1)
        items.append({"product_id": product_id, "qty": qty})
    return items
