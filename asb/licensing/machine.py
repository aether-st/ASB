# Код на русском: кириллица в строках и докстрингах не является «неоднозначными» символами.
# ruff: noqa: RUF001, RUF002, RUF003, RUF100
"""Идентификация компьютера для офлайн-лицензий ASB.

Отпечаток стабилен между запусками процесса: он строится только из постоянных
идентификаторов операционной системы и никогда не использует ``hash()``,
``id()`` или значения, зависящие от ``PYTHONHASHSEED``.

Порядок источников:

1. ``/etc/machine-id`` (затем ``/var/lib/dbus/machine-id``);
2. Windows: ``HKLM\\SOFTWARE\\Microsoft\\Cryptography\\MachineGuid``;
3. macOS: ``IOPlatformUUID`` из вывода ``ioreg``;
4. ``uuid.getnode()`` — аварийный вариант с предупреждением в stderr.

Сетевых вызовов модуль не выполняет.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import platform
import re
import subprocess  # nosec B404 - нужен только для чтения IOPlatformUUID в macOS
import sys
import uuid
from pathlib import Path

FINGERPRINT_LENGTH = 64
MACHINE_CODE_LENGTH = 16
MACHINE_HASH_LENGTH = 8

_FINGERPRINT_NAMESPACE = b"asb-machine-fingerprint-v1:"
BINDING_NAMESPACE = b"ASB-BIND-V1|"
_MACHINE_ID_PATHS = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))
_USABLE_RE = re.compile(r"^[0-9a-zA-Z][0-9a-zA-Z._:-]{7,}$")
_PLATFORM_UUID_RE = re.compile(r'"IOPlatformUUID"\s*=\s*"([^"]+)"')


def machine_fingerprint() -> str:
    """Вернуть стабильный 64-символьный hex-отпечаток компьютера."""
    value, source = _read_raw_machine_id()
    material = _FINGERPRINT_NAMESPACE + source.encode("utf-8") + b":" + value.encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def code_from_fingerprint(fingerprint: str) -> str:
    """Собрать короткий код компьютера из полного отпечатка (одинаково у клиента и продавца)."""
    encoded = base64.b32encode(bytes.fromhex(fingerprint)).decode("ascii").rstrip("=")
    return "-".join(encoded[index:index + 4] for index in range(0, MACHINE_CODE_LENGTH, 4))


def machine_code() -> str:
    """Вернуть короткий код компьютера для UI в формате ``XXXX-XXXX-XXXX-XXXX``.

    Код — это Base32 от отпечатка, усечённый до 16 символов; он предназначен
    для показа пользователю и не заменяет полный отпечаток.
    """
    return code_from_fingerprint(machine_fingerprint())


def binding_for_code(code: str) -> bytes:
    """8 байт привязки лицензии к короткому коду компьютера.

    Продавец видит только код из интерфейса клиента, поэтому привязка считается
    именно от кода (а не от внутреннего отпечатка). Секретности здесь не нужно:
    подделать лицензию всё равно нельзя без подписи Ed25519.
    """
    normalized = "".join(char for char in (code or "").upper() if char.isalnum())
    return hashlib.sha256(BINDING_NAMESPACE + normalized.encode("utf-8")).digest()[:MACHINE_HASH_LENGTH]


def machine_hash8(salt: str = "") -> bytes:
    """Вернуть 8 байт ``HMAC-SHA256(salt, отпечаток)`` для привязки лицензии."""
    return machine_hash8_from_fingerprint(machine_fingerprint(), salt)


def machine_hash8_from_fingerprint(fingerprint: str, salt: str = "") -> bytes:
    """Вернуть 8 байт ``HMAC-SHA256(salt, fingerprint)`` для указанного отпечатка.

    Функция нужна инструментам выпуска ключей: они привязывают лицензию к
    отпечатку чужого компьютера, не вычисляя локальный отпечаток.
    """
    key = salt.encode("utf-8")
    message = fingerprint.strip().lower().encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).digest()[:MACHINE_HASH_LENGTH]


def _clear_cache() -> None:
    """Сбросить кэш отпечатка (нужно тестам и диагностике)."""
    _read_raw_machine_id.cache_clear()


@functools.lru_cache(maxsize=1)
def _read_raw_machine_id() -> tuple[str, str]:
    """Вернуть пару ``(значение, имя источника)`` постоянного идентификатора."""
    for path in _MACHINE_ID_PATHS:
        value = _read_text(path)
        if value is not None and _is_usable(value):
            return value, "machine-id"
    for reader, source in (
        (_read_windows_machine_guid, "windows-machine-guid"),
        (_read_macos_platform_uuid, "macos-platform-uuid"),
    ):
        value = reader()
        if value is not None:
            return value, source
    node = uuid.getnode()
    print(
        "Предупреждение: постоянный идентификатор компьютера не найден, "
        f"используется uuid.getnode() = {node:012x}.",
        file=sys.stderr,
    )
    return f"{node:012x}", "uuid.getnode"


def _read_text(path: Path) -> str | None:
    """Прочитать текстовый файл, вернув ``None`` при любой ошибке доступа."""
    try:
        return path.read_text(encoding="utf-8", errors="ignore").strip()
    except (OSError, ValueError):
        return None


def _is_usable(value: str) -> bool:
    """Проверить, что значение похоже на постоянный идентификатор машины."""
    normalized = value.strip().lower()
    if not normalized or set(normalized) == {"0"}:
        return False
    if normalized in {"uninitialized", "none", "unknown", "null"}:
        return False
    return bool(_USABLE_RE.match(value.strip()))


def _read_windows_machine_guid() -> str | None:
    """Прочитать ``MachineGuid`` из реестра Windows (``None`` вне Windows)."""
    if platform.system() != "Windows":
        return None
    try:
        import winreg
    except ImportError:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
    except OSError:
        return None
    text = str(value).strip()
    return text if _is_usable(text) else None


def _read_macos_platform_uuid() -> str | None:
    """Прочитать ``IOPlatformUUID`` через ``ioreg`` (``None`` вне macOS)."""
    if platform.system() != "Darwin":
        return None
    try:
        completed = subprocess.run(  # nosec B603 B607 - фиксированная системная команда без shell и внешних данных
            # ioreg ищется в PATH намеренно: это системная утилита macOS.
            ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = _PLATFORM_UUID_RE.search(completed.stdout or "")
    if match is None:
        return None
    value = match.group(1).strip()
    return value if _is_usable(value) else None
