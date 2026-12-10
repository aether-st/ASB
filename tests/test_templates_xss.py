"""Регрессия по XSS: данные пользователя не должны попадать в innerHTML без esc()."""

from __future__ import annotations

import re
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"

# поля, которые вводит пользователь (названия товаров, клиенты, логины, заметки операций)
USER_FIELDS = (
    r"p\.name", r"p\.category", r"p\.barcode",
    r"o\.client", r"o\.created_by", r"i\.name", r"o\.items",
    r"u\.username", r"u\.role",
    r"t\.note", r"t\.category", r"t\.account",
    r"d\.client",
)
INTERPOLATION = re.compile(r"\$\{([^{}]*)\}")
ESCAPED = re.compile(r"^esc(Attr)?\(")
COMPARISON = re.compile(r"^\s*(===|!==|==|!=|<=|>=|<|>)")


def _template_files() -> list[Path]:
    return sorted(TEMPLATES.glob("*.html"))


def _interpolates_user_text(expression: str) -> bool:
    """True, если в выражение подставляется значение поля, а не только сравнение с ним.

    `${u.role === 'director' ? 'done' : 'new'}` безопасно (в вывод идут литералы),
    а `${p.name}` — нет.
    """
    for field in USER_FIELDS:
        for match in re.finditer(field, expression):
            if COMPARISON.match(expression[match.end():]):
                continue
            return True
    return False


def test_escape_helpers_exist_in_base_template():
    base = (TEMPLATES / "base.html").read_text(encoding="utf-8")
    assert "const esc=" in base
    assert "const escAttr=esc" in base


def test_every_user_field_interpolation_is_escaped():
    offenders: list[str] = []
    for path in _template_files():
        text = path.read_text(encoding="utf-8")
        for match in INTERPOLATION.finditer(text):
            expression = match.group(1).strip()
            if not _interpolates_user_text(expression):
                continue
            # допускаем esc(...) в начале и внутри выражений вида `${esc(x)}` / `${a?esc(b):''}`
            if ESCAPED.match(expression) or re.search(r"esc(Attr)?\(", expression):
                continue
            line = text[: match.start()].count("\n") + 1
            offenders.append(f"{path.name}:{line}: ${{{expression}}}")
    assert not offenders, "неэкранированные данные в шаблонах:\n" + "\n".join(offenders)


def test_no_external_scripts_left_in_templates():
    """Внешние <script src="http...> — исполнение чужого кода и поломка офлайна."""
    offenders = []
    for path in _template_files():
        text = path.read_text(encoding="utf-8")
        if re.search(r'<script[^>]+src="https?://', text):
            offenders.append(path.name)
    assert not offenders, f"внешние скрипты: {offenders}"


def test_qrcode_library_is_vendored(app):
    vendored = Path(app.static_folder) / "vendor" / "html5-qrcode.min.js"
    assert vendored.exists() and vendored.stat().st_size > 100_000


def test_security_headers_present(client):
    response = client.get("/login")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    assert "script-src 'self'" in response.headers["Content-Security-Policy"]


def test_api_responses_are_not_cached(director):
    response = director.get("/api/products")
    assert response.headers["Cache-Control"] == "no-store"


def test_session_cookie_flags(director):
    response = director.post("/api/auth/login", json={"username": "director", "password": "director-test-password"})
    cookie = response.headers.get("Set-Cookie", "")
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie
