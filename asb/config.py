"""Конфигурация ASB: чтение .env, безопасные значения по умолчанию.

Правила:
* секреты и пароли НЕ имеют небезопасных значений по умолчанию — если их нет в .env,
  они генерируются и записываются в .env (первый запуск остаётся «просто работает»);
* в тестах запись в .env отключается (persist=False), база путей подменяется на tmp_path;
* всё, что можно настроить, читается из переменных окружения, а не из кода.
"""

from __future__ import annotations

import logging
import os
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

log = logging.getLogger("asb.config")

INSECURE_SECRET_VALUES = {"", "dev-secret", "changeme", "secret", "asb"}
ENV_FILE_NAME = ".env"

# ключи, которые приложение умеет дописывать в .env при первом запуске
GENERATED_KEYS = (
    "FLASK_SECRET_KEY",
    "LICENSE_SECRET_SALT",
    "DIRECTOR_PASSWORD",
    "STAFF_PASSWORD",
)

TRUTHY = {"1", "true", "yes", "on", "да"}


def _as_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in TRUTHY


def _as_int(raw: str | None, default: int) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _as_float(raw: str | None, default: float) -> float:
    """Прочитать число с плавающей точкой (для процентов комиссии)."""
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _write_env_var(path: Path, key: str, value: str) -> None:
    """Дописать/обновить переменную в .env, не затирая остальные строки и комментарии."""
    lines: list[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8").splitlines()
    replaced = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        if stripped.partition("=")[0].strip() == key:
            lines[i] = f"{key}={value}"
            replaced = True
            break
    if not replaced:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("# Сгенерировано ASB автоматически при первом запуске")
        lines.append(f"{key}={value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:  # pragma: no cover - Windows/ФС без chmod
        pass


def _parse_public_keys(raw: str | None) -> dict[int, str]:
    """ASB_LICENSE_PUBKEYS="1:<hex|pem>,2:<hex>" -> {key_id: значение}."""
    keys: dict[int, str] = {}
    for chunk in (raw or "").split(","):
        chunk = chunk.strip()
        if not chunk or ":" not in chunk:
            continue
        kid, _, value = chunk.partition(":")
        try:
            keys[int(kid)] = value.strip()
        except ValueError:
            log.warning("Некорректный key_id в ASB_LICENSE_PUBKEYS: %r", chunk)
    return keys


@dataclass
class Settings:
    """Все настройки приложения в одном месте."""

    base_dir: Path
    env_file: Path
    secret_key: str
    director_password: str
    staff_password: str
    license_salt: str
    # где лежит код (шаблоны и статика) — не зависит от каталога данных
    code_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)

    # лицензирование: только офлайн-ключи Ed25519, сети не требуется
    license_public_keys: dict[int, str] = field(default_factory=dict)
    trial_days: int = 3

    # доступ
    allow_self_registration: bool = True
    login_max_tries: int = 5
    login_lock_minutes: int = 15
    session_days: int = 14
    session_cookie_secure: bool = False
    allow_insecure_dev: bool = False

    # сервер и данные
    host: str = "127.0.0.1"
    port: int = 5000
    backup_interval_hours: int = 24
    backup_keep: int = 14
    receipt_interval_seconds: int = 30
    log_level: str = "INFO"

    # надёжность БД (как в 1С: подтверждённые операции не теряются при падении)
    sqlite_synchronous: str = "FULL"
    sqlite_busy_timeout_ms: int = 5000
    integrity_check: bool = True

    # приём оплаты (необязательно)
    yookassa_shop_id: str = ""
    yookassa_secret_key: str = ""
    # Комиссия площадки в процентах от тарифа: покрывает эквайринг (ЮKassa берёт
    # около 3,5%) и НПД. 0 — включено в цену тарифа, покупатель платит ровно 499 ₽.
    platform_fee_percent: float = 0.0
    # Куда вернуть покупателя после оплаты. По умолчанию — своя же страница
    # активации; сервис выдачи лицензий подставляет страницу с ключом.
    payment_return_url: str = ""
    # Адрес сервиса выдачи лицензий (license-server). Нужен только чтобы показать
    # ключ на экране активации после оплаты; проверка лицензии в сеть не ходит.
    license_service_url: str = ""

    @property
    def instance_dir(self) -> Path:
        return self.base_dir / "instance"

    @property
    def db_path(self) -> Path:
        return self.instance_dir / "asb.db"

    @property
    def users_file(self) -> Path:
        return self.base_dir / "users.json"

    @property
    def license_file(self) -> Path:
        return self.base_dir / "license.key"

    @property
    def backups_dir(self) -> Path:
        return self.base_dir / "backups"

    @property
    def logs_dir(self) -> Path:
        return self.base_dir / "logs"

    @property
    def templates_dir(self) -> Path:
        return self.code_dir / "templates"

    @property
    def static_dir(self) -> Path:
        return self.code_dir / "static"

    def trial_paths(self) -> list[Path]:
        """Два независимых места для метки триала (сброс одного не продлевает триал)."""
        return [self.instance_dir / ".trial.json", Path.home() / ".asb_config.json"]


def load_settings(
    base_dir: Path | str | None = None,
    env_file: Path | str | None = None,
    persist: bool = True,
) -> Settings:
    """Собрать настройки: .env -> окружение -> безопасные значения по умолчанию."""
    if base_dir is None and os.getenv("ASB_BASE_DIR") is None and getattr(sys, "frozen", False):
        # В собранном виде рабочие файлы лежат рядом с исполняемым файлом
        base_dir = Path(sys.executable).resolve().parent
    root = Path(base_dir or os.getenv("ASB_BASE_DIR") or Path(__file__).resolve().parent.parent)
    root = root.resolve()
    env_path = Path(env_file) if env_file else root / ENV_FILE_NAME

    if env_path.exists():
        load_dotenv(env_path, override=False)

    generated: dict[str, str] = {}

    def value(key: str, generator) -> str:
        raw = os.getenv(key)
        if raw:
            if key == "FLASK_SECRET_KEY" and raw.strip() in INSECURE_SECRET_VALUES:
                log.warning("FLASK_SECRET_KEY в .env выглядит небезопасно — заменяю на сгенерированный")
            else:
                return raw
        produced = generator()
        generated[key] = produced
        os.environ[key] = produced
        return produced

    secret_key = value("FLASK_SECRET_KEY", lambda: secrets.token_hex(32))
    license_salt = value("LICENSE_SECRET_SALT", lambda: secrets.token_hex(16))
    director_password = value("DIRECTOR_PASSWORD", lambda: secrets.token_urlsafe(9))
    staff_password = value("STAFF_PASSWORD", lambda: secrets.token_urlsafe(9))

    if generated and persist:
        try:
            for key, produced in generated.items():
                _write_env_var(env_path, key, produced)
            log.warning(
                "Секреты отсутствовали и сгенерированы, записаны в %s: %s",
                env_path, ", ".join(sorted(generated)),
            )
        except OSError as exc:  # pragma: no cover - ФС только для чтения
            log.error("Не удалось записать .env (%s); работаю со сгенерированными значениями", exc)

    settings = Settings(
        base_dir=root,
        env_file=env_path,
        secret_key=secret_key,
        director_password=director_password,
        staff_password=staff_password,
        license_salt=license_salt,
        license_public_keys=_parse_public_keys(os.getenv("ASB_LICENSE_PUBKEYS")),
        trial_days=_as_int(os.getenv("ASB_TRIAL_DAYS"), 3),
        allow_self_registration=_as_bool(os.getenv("ASB_SELF_REGISTRATION"), True),
        login_max_tries=_as_int(os.getenv("ASB_LOGIN_MAX_TRIES"), 5),
        login_lock_minutes=_as_int(os.getenv("ASB_LOGIN_LOCK_MINUTES"), 15),
        session_days=_as_int(os.getenv("ASB_SESSION_DAYS"), 14),
        session_cookie_secure=_as_bool(os.getenv("ASB_SESSION_COOKIE_SECURE"), False),
        allow_insecure_dev=_as_bool(os.getenv("ASB_ALLOW_INSECURE_DEV"), False),
        host=os.getenv("ASB_HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=_as_int(os.getenv("ASB_PORT"), 5000),
        backup_interval_hours=max(1, _as_int(os.getenv("ASB_BACKUP_INTERVAL_HOURS"), 24)),
        receipt_interval_seconds=max(5, _as_int(os.getenv("ASB_RECEIPT_INTERVAL_SECONDS"), 30)),
        backup_keep=max(1, _as_int(os.getenv("ASB_BACKUP_KEEP"), 14)),
        log_level=os.getenv("ASB_LOG_LEVEL", "INFO").strip().upper() or "INFO",
        sqlite_synchronous=os.getenv("ASB_SQLITE_SYNCHRONOUS", "FULL").strip().upper() or "FULL",
        sqlite_busy_timeout_ms=max(0, _as_int(os.getenv("ASB_SQLITE_BUSY_TIMEOUT_MS"), 5000)),
        integrity_check=_as_bool(os.getenv("ASB_INTEGRITY_CHECK"), True),
        yookassa_shop_id=os.getenv("YOOKASSA_SHOP_ID", "").strip(),
        yookassa_secret_key=os.getenv("YOOKASSA_SECRET_KEY", "").strip(),
        platform_fee_percent=max(0.0, _as_float(os.getenv("ASB_PLATFORM_FEE_PERCENT"), 0.0)),
        payment_return_url=os.getenv("ASB_PAYMENT_RETURN_URL", "").strip(),
        license_service_url=os.getenv("ASB_LICENSE_SERVICE_URL", "").strip(),
    )
    return settings
