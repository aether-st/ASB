"""Фаззинг API: любые «мусорные» данные должны давать 4xx, а не 5xx и не падение.

Тест детерминированный (фиксированное зерно), поэтому одинаково ведёт себя в CI:
перебирает все изменяющие эндпоинты и кормит их мутациями — пустые значения,
чужие типы, огромные строки, юникод, управляющие символы, вложенные структуры,
NaN/Infinity, HTML и SQL-подобные строки — от имени директора и от имени продавца.
"""

from __future__ import annotations

import json
import random
from urllib.parse import quote

import pytest

SEED = 20261210

MUTATIONS: list[object] = [
    None,
    "",
    " ",
    "\x00\x01\x02",
    "я" * 5000,
    "A" * 20000,
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "'; DROP TABLE product; --",
    "../../etc/passwd",
    "-1",
    "NaN",
    "Infinity",
    "1e999",
    "0x10",
    True,
    False,
    0,
    -1,
    1,
    10**19,
    -10**19,
    1.5,
    [],
    [1, 2, 3],
    [{"a": 1}],
    {},
    {"nested": {"deep": {"deeper": [1, 2, 3]}}},
    {"product_id": "abc", "qty": "xyz"},
    {"items": "не список"},
    {"items": [{"product_id": None, "qty": None}]},
]

WRITE_ENDPOINTS = (
    ("POST", "/api/products"),
    ("PUT", "/api/products/1"),
    ("DELETE", "/api/products/1"),
    ("POST", "/api/purchase"),
    ("POST", "/api/orders"),
    ("PUT", "/api/orders/1/status"),
    ("POST", "/api/finance/tx"),
    ("DELETE", "/api/finance/tx/1"),
    ("POST", "/api/auth/register"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/restore"),
    ("DELETE", "/api/users/nobody"),
    ("POST", "/api/activate"),
    ("POST", "/api/pay"),
)

BAD_PATHS = (
    "/api/products/0",
    "/api/products/-1",
    "/api/products/99999999999999999999",
    "/api/orders/0/status",
    "/api/finance/tx/0",
    "/api/products/barcode/" + quote("../../etc/passwd"),
    "/api/products/barcode/" + quote("' OR 1=1 --"),
    "/api/lookup/" + quote("<script>"),
    "/api/lookup/../../../etc/passwd",
    "/api/users/" + quote("../../etc/passwd"),
    "/api/users/" + quote("я" * 300),
    "/receipt/999999",
    "/receipt/-1",
)

BAD_QUERY = (
    "/api/audit?limit=abc",
    "/api/audit?limit=-5",
    "/api/audit?limit=99999999999999999999",
    "/api/audit?action=" + quote("<script>"),
    "/api/audit?username=" + quote("' OR 1=1 --"),
    "/api/products?limit=" + quote("NaN"),
)


def _assert_not_broken(response, label: str) -> None:
    body = response.get_data(as_text=True)
    # 503 допустим только как осознанный отказ «сервис не настроен» (например, ЮKassa).
    # Ответ — JSON, поэтому кириллица в теле экранирована: смотрим разобранное значение.
    expected_refusal = False
    if response.status_code == 503 and response.is_json:
        try:
            expected_refusal = "не настроена" in str((response.get_json() or {}).get("error", ""))
        except ValueError:
            expected_refusal = False
    assert response.status_code < 500 or expected_refusal, (
        f"{label}: получен {response.status_code}: {body[:200]}"
    )
    assert "Traceback (most recent call last)" not in body, f"{label}: утечка трассировки"
    if response.is_json:
        json.loads(body)  # ответ должен оставаться корректным JSON


@pytest.mark.parametrize("client_fixture", ("director", "staff"))
def test_fuzz_write_endpoints(request, client_fixture):
    client = request.getfixturevalue(client_fixture)
    rng = random.Random(SEED)
    for method, path in WRITE_ENDPOINTS:
        for payload in MUTATIONS:
            response = client.open(path, method=method, json=payload)
            _assert_not_broken(response, f"{client_fixture} {method} {path} {payload!r}")

        # случайные словари из тех же значений
        for _ in range(20):
            random_payload = {rng.choice(["name", "price", "cost", "stock", "items", "role", "qty", "key"]):
                              rng.choice(MUTATIONS) for _ in range(rng.randint(1, 4))}
            response = client.open(path, method=method, json=random_payload)
            _assert_not_broken(response, f"{client_fixture} {method} {path} {random_payload!r}")


@pytest.mark.parametrize("client_fixture", ("director", "staff"))
def test_fuzz_body_not_json(request, client_fixture):
    """Тело не JSON (текст, бинарь, пустое) не должно ронять обработчик."""
    client = request.getfixturevalue(client_fixture)
    for method, path in WRITE_ENDPOINTS:
        for data, content_type in (
            (b"", "application/json"),
            (b"not-a-json", "application/json"),
            (b"{", "application/json"),
            (b"\xff\xfe\x00", "application/octet-stream"),
            ("имя=тест".encode(), "application/x-www-form-urlencoded"),
        ):
            response = client.open(path, method=method, data=data, content_type=content_type)
            _assert_not_broken(response, f"{client_fixture} {method} {path} body={data!r}")


@pytest.mark.parametrize("client_fixture", ("director", "staff"))
def test_fuzz_paths_and_query(request, client_fixture):
    client = request.getfixturevalue(client_fixture)
    for path in BAD_PATHS + BAD_QUERY:
        for method in ("GET", "POST", "DELETE"):
            response = client.open(path, method=method, json={})
            _assert_not_broken(response, f"{client_fixture} {method} {path}")


def test_fuzz_headers_do_not_break(client):
    """Странные заголовки не должны приводить к 500."""
    for headers in (
        {"X-Forwarded-For": "1.2.3.4"},
        {"X-Forwarded-For": "'; DROP TABLE audit_log; --"},
        {"Content-Type": "application/json; charset=utf-8"},
        {"Accept": "application/xml"},
        {"User-Agent": "я" * 3000},
        {"Referer": "/" * 500},
    ):
        response = client.get("/api/products", headers=headers)
        _assert_not_broken(response, f"headers={headers!r}")


def test_fuzz_restore_with_hostile_files(director):
    """Восстановление базы: мусорные файлы не должны ломать приложение."""
    import io

    samples = [
        b"",
        b"\x00\x01\x02\x03",
        b"[]",
        '"строка"'.encode(),
        b'{"products": 123}',
        b'{"products": [1,2,3]}',
        b'{"products": [{"id": "abc"}]}',
        b'{"products": [{"id": 1, "name": "x", "price": "NaN", "stock": -1}]}',
        b'{"products": [], "cash_tx": [{"account_id": 999}]}',
        '{"products": [], "orders": [{"id": 1, "created_at": "не дата"}]}'.encode(),
        b'{"version": 1, "products": [{"id": 1, "name": "' + b"x" * 5000 + b'", "price": 1}]}',
    ]
    for sample in samples:
        response = director.post(
            "/api/restore",
            data={"file": (io.BytesIO(sample), "backup.json")},
            content_type="multipart/form-data",
        )
        _assert_not_broken(response, f"restore {sample[:40]!r}")


def test_fuzz_does_not_break_following_work(director):
    """После фаззинга приложение продолжает нормально работать."""
    response = director.post("/api/products", json={"name": "После фаззинга", "price": 100, "cost": 50, "stock": 3})
    assert response.status_code == 200
    product_id = response.get_json()["id"]

    order = director.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 2}]}
    )
    assert order.status_code == 200 and order.get_json()["total"] == 200

    assert director.get("/api/today").status_code == 200
    assert director.get("/api/finance/summary").status_code == 200
