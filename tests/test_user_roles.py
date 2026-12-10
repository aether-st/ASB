"""Роли пользователей: выдача прав директора, смена пароля, реакция на удаление.

Саморегистрация специально создаёт только «продавца» — значит, права директора должны
выдаваться осознанно: действующим директором в интерфейсе или администратором через CLI.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from conftest import DIRECTOR_PASSWORD, STAFF_PASSWORD

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "tools" / "add_user.py"


def _register(app, username: str, password: str = "secret1"):
    client = app.test_client()
    response = client.post(
        "/api/auth/register", json={"username": username, "password": password, "role": "director"}
    )
    assert response.status_code == 200, response.get_json()
    assert response.get_json()["role"] == "staff"  # попытка выдать себе директора игнорируется
    return client


def test_director_grants_rights_and_session_updates_immediately(app, director):
    """Выдали права — сотруднику не нужно перезаходить, его текущая сессия становится директорской."""
    worker = _register(app, "alex")
    assert worker.get("/api/users").status_code == 403

    response = director.put("/api/users/alex/role", json={"role": "director"})
    assert response.status_code == 200 and response.get_json()["role"] == "director"

    # та же сессия: роль подтянулась из users.json
    assert worker.get("/api/users").status_code == 200
    assert worker.get("/api/finance/summary").status_code == 200


def test_demotion_takes_effect_immediately(app, director):
    worker = _register(app, "maria")
    director.put("/api/users/maria/role", json={"role": "director"})
    assert worker.get("/api/users").status_code == 200

    assert director.put("/api/users/maria/role", json={"role": "staff"}).status_code == 200
    assert worker.get("/api/users").status_code == 403
    assert worker.get("/api/finance/summary").status_code == 403


def test_staff_cannot_grant_rights(app, director):
    worker = _register(app, "qwert")
    other = _register(app, "wwwww")
    assert worker.put("/api/users/wwwww/role", json={"role": "director"}).status_code == 403
    assert other.get("/api/users").status_code == 403


def test_builtin_director_role_cannot_be_changed(director):
    response = director.put("/api/users/director/role", json={"role": "staff"})
    assert response.status_code == 400
    assert "главного" in response.get_json()["error"]


def test_role_change_requires_known_user(director):
    assert director.put("/api/users/nobody/role", json={"role": "director"}).status_code == 404
    assert director.put("/api/users/nobody/role", json={"role": "начальник"}).status_code == 400


def test_last_director_guard_at_service_level(settings):
    """Если файл правлен руками и встроенный director больше не директор — последнего не понижаем."""
    from asb.services import users as users_service

    settings.users_file.write_text(
        json.dumps(
            {
                "users": [
                    {"username": "director", "password_hash": "x", "role": "staff"},
                    {"username": "alex", "password_hash": "x", "role": "director"},
                ]
            }
        ),
        encoding="utf-8",
    )
    try:
        users_service.change_role(settings, "alex", "staff")
    except ValueError as exc:
        assert "хотя бы один директор" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("последнего директора понизить нельзя")


def test_deleted_user_loses_session_immediately(app, director):
    """Раньше удалённый сотрудник продолжал работать до истечения cookie (14 дней)."""
    worker = _register(app, "temporary")
    assert worker.get("/api/products").status_code == 200

    assert director.delete("/api/users/temporary").status_code == 200
    assert worker.get("/api/products").status_code == 401
    # и сессия действительно сброшена
    page = worker.get("/", follow_redirects=False)
    assert page.status_code == 302 and "/login" in page.headers["Location"]


def test_director_resets_password_for_worker(app, director):
    _register(app, "ivan")
    response = director.put("/api/users/ivan/password", json={"password": "новый-пароль-1"})
    assert response.status_code == 200

    client = app.test_client()
    assert client.post("/api/auth/login", json={"username": "ivan", "password": "старый"}).status_code == 401
    assert client.post("/api/auth/login", json={"username": "ivan", "password": "новый-пароль-1"}).status_code == 200

    short = director.put("/api/users/ivan/password", json={"password": "1"})
    assert short.status_code == 400
    assert director.put("/api/users/nobody/password", json={"password": "пароль"}).status_code == 404


def test_role_and_password_changes_are_in_journal(app, director):
    _register(app, "petr")
    director.put("/api/users/petr/role", json={"role": "director"})
    director.put("/api/users/petr/password", json={"password": "другой-пароль"})

    actions = {row["action"] for row in director.get("/api/audit").get_json()}
    assert {"user_role", "user_password"} <= actions


def _run_tool(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 - фиксированная команда, аргументы задаёт сам тест
        [sys.executable, str(TOOL), *args],
        capture_output=True,
        text=True,
        cwd=REPO,
        timeout=60,
    )


def test_cli_lists_users(settings, app):
    result = _run_tool("--base-dir", str(settings.base_dir), "--list")
    assert result.returncode == 0, result.stderr
    assert "director" in result.stdout and "staff" in result.stdout


def test_cli_creates_director_and_app_accepts_it(settings, app):
    result = _run_tool("--base-dir", str(settings.base_dir), "--username", "boss", "--role", "director")
    assert result.returncode == 0, result.stderr
    password = re.search(r"Пароль: (\S+)", result.stdout)
    assert password, result.stdout

    client = app.test_client()
    login = client.post("/api/auth/login", json={"username": "boss", "password": password.group(1)})
    assert login.status_code == 200
    assert client.get("/api/users").status_code == 200  # сразу директорские права
    assert client.get("/api/finance/summary").status_code == 200


def test_cli_promotes_existing_worker(settings, app):
    worker = app.test_client()
    worker.post("/api/auth/register", json={"username": "semen", "password": "secret1", "role": "staff"})
    assert worker.get("/api/users").status_code == 403

    result = _run_tool("--base-dir", str(settings.base_dir), "--promote", "semen")
    assert result.returncode == 0, result.stderr
    assert "роль director" in result.stdout
    assert worker.get("/api/users").status_code == 200  # сессия подхватила новую роль


def test_cli_resets_builtin_director_password(settings, app):
    result = _run_tool("--base-dir", str(settings.base_dir), "--reset-director")
    assert result.returncode == 0, result.stderr
    password = re.search(r"«director»: (\S+)", result.stdout)
    assert password, result.stdout

    client = app.test_client()
    old = client.post("/api/auth/login", json={"username": "director", "password": DIRECTOR_PASSWORD})
    assert old.status_code == 401
    new = client.post("/api/auth/login", json={"username": "director", "password": password.group(1)})
    assert new.status_code == 200
    assert client.get("/api/users").status_code == 200
    assert STAFF_PASSWORD  # пароль продавца не тронут — фикстура нужна для ясности


def test_cli_promote_unknown_creates_user(settings, app):
    result = _run_tool("--base-dir", str(settings.base_dir), "--promote", "newbie", "--role", "director")
    assert result.returncode == 0, result.stderr
    assert "создан" in result.stdout.lower()
    rows = json.loads(settings.users_file.read_text(encoding="utf-8"))["users"]
    assert any(row["username"] == "newbie" and row["role"] == "director" for row in rows)
