"""Права доступа: аноним, продавец, директор (по итогам аудита)."""

from __future__ import annotations

import pytest

ANON_PAGES = ("/", "/sale", "/products", "/orders", "/finance", "/admin", "/receipt/1")
ANON_APIS = (
    "/api/products",
    "/api/orders",
    "/api/today",
    "/api/stats",
    "/api/finance/summary",
    "/api/finance/tx",
    "/api/backup",
    "/api/users",
)
DIRECTOR_ONLY_APIS = (
    "/api/finance/summary",
    "/api/finance/tx",
    "/api/backup",
    "/api/users",
)


@pytest.mark.parametrize("path", ANON_PAGES)
def test_anonymous_pages_redirect_to_login(client, path):
    response = client.get(path)
    assert response.status_code == 302
    assert "/login" in response.headers["Location"]


@pytest.mark.parametrize("path", ANON_APIS)
def test_anonymous_apis_are_401(client, path):
    response = client.get(path)
    assert response.status_code == 401
    assert response.get_json() == {"error": "не авторизован"}


def test_anonymous_get_machine_code_is_open_by_design(client):
    """Код компьютера нужен до входа — это единственный открытый API."""
    response = client.get("/api/get_machine_code")
    assert response.status_code == 200
    assert len(response.get_json()["code"]) == 19


@pytest.mark.parametrize("path", DIRECTOR_ONLY_APIS)
def test_staff_gets_403_on_director_apis(staff, path):
    assert staff.get(path).status_code == 403


@pytest.mark.parametrize("path", ("/finance", "/admin"))
def test_staff_redirected_from_director_pages(staff, path):
    response = staff.get(path)
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")


def test_staff_cannot_write_products_or_purchases(staff):
    assert staff.post("/api/products", json={"name": "x", "price": 1}).status_code == 403
    assert staff.post("/api/purchase", json={"product_id": 1, "qty": 1, "cost": 1}).status_code == 403
    assert staff.delete("/api/products/1").status_code == 403


def test_staff_does_not_see_cost(staff, director):
    director.post("/api/products", json={"name": "Кофе", "price": 100, "cost": 60, "stock": 5})
    rows = staff.get("/api/products").get_json()
    assert rows and all("cost" not in row for row in rows)


def test_staff_cannot_cancel_order(director, staff):
    """Отмена заказа убирает проводку из кассы — это разрешено только директору."""
    product_id = director.post(
        "/api/products", json={"name": "Чай", "price": 50, "cost": 20, "stock": 9}
    ).get_json()["id"]
    order_id = director.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 1}]}
    ).get_json()["id"]

    response = staff.put(f"/api/orders/{order_id}/status", json={"status": "cancelled"})
    assert response.status_code == 403
    assert director.get("/api/orders").get_json()[0]["status"] == "new"


def test_staff_can_mark_order_done(director, staff):
    product_id = director.post(
        "/api/products", json={"name": "Булка", "price": 30, "cost": 10, "stock": 4}
    ).get_json()["id"]
    order_id = director.post(
        "/api/orders", json={"payment": "cash", "items": [{"product_id": product_id, "qty": 1}]}
    ).get_json()["id"]
    assert staff.put(f"/api/orders/{order_id}/status", json={"status": "done"}).status_code == 200
    assert director.get("/api/orders").get_json()[0]["status"] == "done"


def test_self_registration_cannot_create_director(app, director):
    """Главный пункт аудита: аноним не может получить роль директора."""
    anonymous = app.test_client()  # отдельный клиент: фикстура director уже вошла
    response = anonymous.post(
        "/api/auth/register",
        json={"username": "attacker", "password": "secret1", "role": "director"},
    )
    assert response.status_code == 200
    assert response.get_json()["role"] == "staff"
    # и прав директора у него нет
    assert anonymous.get("/api/users").status_code == 403
    assert anonymous.get("/api/backup").status_code == 403
    assert anonymous.get("/api/finance/summary").status_code == 403


def test_director_can_create_director_and_keeps_his_own_session(director):
    response = director.post(
        "/api/auth/register",
        json={"username": "second_boss", "password": "secret1", "role": "director"},
    )
    assert response.status_code == 200
    assert response.get_json()["role"] == "director"
    # сессия директора не подменилась новым пользователем
    assert director.get("/api/users").status_code == 200
    users = director.get("/api/users").get_json()
    assert {u["username"] for u in users} >= {"director", "second_boss"}


def test_registration_can_be_disabled(settings, monkeypatch, license_keys):
    from asb import create_app

    monkeypatch.setenv("ASB_SELF_REGISTRATION", "0")
    from asb.config import load_settings

    disabled = load_settings(base_dir=settings.base_dir, env_file=settings.env_file, persist=False)
    client = create_app(disabled, testing=True, start_background=False).test_client()
    response = client.post("/api/auth/register", json={"username": "x", "password": "secret1"})
    assert response.status_code == 403


def test_shutdown_requires_director(app, staff, director):
    """Завершить работу программы может только директор: продавец и аноним — нет."""
    anon = app.test_client()  # отдельный клиент: фикстура director входит тем же client
    assert anon.post("/api/shutdown").status_code == 401
    assert staff.post("/api/shutdown").status_code == 403
    response = director.post("/api/shutdown")
    assert response.status_code == 200
    # в тестовом режиме сервер остаётся жив, иначе тесты убивали бы сами себя
    assert response.get_json() == {
        "ok": True,
        "stopped": False,
        "note": "тестовый режим: сервер не останавливается",
    }


def test_shutdown_is_not_available_over_get(client):
    """Остановка — только POST: случайный переход по ссылке не должен гасить программу."""
    assert client.get("/api/shutdown").status_code == 405
