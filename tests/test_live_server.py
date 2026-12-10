"""DAST-прогон по живому HTTP: приложение поднимается настоящим сервером и проверяется снаружи.

Тест-клиент Flask не проходит через WSGI-сервер, реальные заголовки, ограничение размера
запроса и многопоточность. Здесь поднимается werkzeug-сервер на свободном порту, и все
проверки идут по сети — как это делает браузер клиента.
"""

from __future__ import annotations

import threading

import pytest
import requests
from conftest import DIRECTOR_PASSWORD, STAFF_PASSWORD
from werkzeug.serving import make_server


@pytest.fixture()
def live_server(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        yield base
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _login(base: str, username: str, password: str) -> requests.Session:
    session = requests.Session()
    response = session.post(f"{base}/api/auth/login", json={"username": username, "password": password}, timeout=10)
    assert response.status_code == 200, response.text
    return session


def test_live_anonymous_matrix(live_server):
    """Снаружи: страницы уводят на вход, API отвечает 401."""
    for path in ("/", "/sale", "/products", "/orders", "/finance", "/admin"):
        response = requests.get(live_server + path, allow_redirects=False, timeout=10)
        assert response.status_code == 302 and "/login" in response.headers["Location"], path
    for path in ("/api/products", "/api/orders", "/api/today", "/api/finance/summary", "/api/backup", "/api/audit"):
        response = requests.get(live_server + path, timeout=10)
        assert response.status_code == 401, path
        assert response.json() == {"error": "не авторизован"}


def test_live_director_flow_and_headers(live_server):
    director = _login(live_server, "director", DIRECTOR_PASSWORD)

    page = director.get(f"{live_server}/", timeout=10)
    assert page.status_code == 200
    assert page.headers["X-Content-Type-Options"] == "nosniff"
    assert page.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["Content-Security-Policy"]
    assert "unpkg.com" not in page.text  # внешних скриптов больше нет

    product = director.post(
        f"{live_server}/api/products", json={"name": "Живой товар", "price": 250, "cost": 100, "stock": 4}, timeout=10
    )
    assert product.status_code == 200
    product_id = product.json()["id"]

    order = director.post(
        f"{live_server}/api/orders",
        json={"client_name": "Живой клиент", "payment": "cash", "items": [{"product_id": product_id, "qty": 2}]},
        timeout=10,
    )
    assert order.status_code == 200 and order.json()["total"] == 500

    receipt = director.get(f"{live_server}/receipt/{order.json()['id']}", timeout=10)
    assert receipt.status_code == 200 and "Чек" in receipt.text

    journal = director.get(f"{live_server}/api/audit?action=order_create", timeout=10)
    assert journal.status_code == 200 and journal.json()
    assert journal.headers["Cache-Control"] == "no-store"

    static = director.get(f"{live_server}/static/vendor/html5-qrcode.min.js", timeout=10)
    assert static.status_code == 200 and len(static.content) > 100_000


def test_live_staff_is_limited(live_server):
    staff = _login(live_server, "staff", STAFF_PASSWORD)
    for path in ("/api/finance/summary", "/api/users", "/api/backup", "/api/audit"):
        assert staff.get(live_server + path, timeout=10).status_code == 403, path
    assert staff.post(live_server + "/api/products", json={"name": "нельзя"}, timeout=10).status_code == 403
    assert staff.get(live_server + "/finance", allow_redirects=False, timeout=10).status_code == 302


def test_live_parallel_requests_are_stable(live_server):
    """Многопоточность: 40 одновременных запросов — ни одного 5xx."""
    director = _login(live_server, "director", DIRECTOR_PASSWORD)
    results: list[int] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        response = director.get(f"{live_server}/api/products", timeout=15)
        with lock:
            results.append(response.status_code)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert results.count(200) == 40, results


def test_live_big_payload_is_rejected_not_crashed(live_server):
    """Ограничение размера запроса работает: сервер отвечает 4xx, а не падает."""
    director = _login(live_server, "director", DIRECTOR_PASSWORD)
    huge = {"name": "x" * (40 * 1024 * 1024)}
    response = director.post(f"{live_server}/api/products", json=huge, timeout=30)
    assert 400 <= response.status_code < 500, response.status_code


def test_live_unknown_api_returns_json_error(live_server):
    director = _login(live_server, "director", DIRECTOR_PASSWORD)
    response = director.get(f"{live_server}/api/no-such-thing", timeout=10)
    assert response.status_code == 404
    assert isinstance(response.json(), dict) and "error" in response.json()
