# Код на русском: кириллица в строках и докстрингах не является «неоднозначными» символами.
# ruff: noqa: RUF001, RUF002, RUF003, RUF100
"""Тесты офлайн-лицензирования ASB (Ed25519).

Фикстуры объявлены внутри файла; ``conftest.py`` намеренно не используется,
все временные файлы пишутся в ``tmp_path``.
"""

from __future__ import annotations

import base64
import json
import os
import re
import struct
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from asb.licensing.machine import (  # noqa: E402, RUF100
    binding_for_code,
    code_from_fingerprint,
    machine_code,
    machine_fingerprint,
    machine_hash8,
)
from asb.licensing.store import (  # noqa: E402, RUF100
    TrialStore,
    clear_license_file,
    load_license_file,
    save_license_file,
)
from asb.licensing.tokens import (  # noqa: E402, RUF100
    PLAN_DAYS,
    PLAN_NAMES,
    UNBOUND_MACHINE_HASH,
    UTC,
    LicenseError,
    issue_token,
    normalize_token,
    plan_from_name,
    verify_token,
)

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
DAY = 86400
TOKEN_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
FINGERPRINT_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
MACHINE_CODE_RE = re.compile(r"^[A-Z2-7]{4}(-[A-Z2-7]{4}){3}$")


def _make_keypair() -> tuple[Ed25519PrivateKey, str, str]:
    """Сгенерировать ключ Ed25519 и вернуть его вместе с PEM-представлениями."""
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return key, private_pem, public_pem


@pytest.fixture()
def keypair() -> tuple[str, str]:
    """Пара «приватный PEM, публичный PEM» основного издателя."""
    _, private_pem, public_pem = _make_keypair()
    return private_pem, public_pem


@pytest.fixture()
def other_public_pem() -> str:
    """Публичный ключ постороннего издателя."""
    return _make_keypair()[2]


def _body(token: str) -> str:
    """Вернуть Base32-тело канонического токена без дефисов."""
    normalized = normalize_token(token)
    return normalized.split("-", 1)[1].replace("-", "")


def _token_from_body(body: str) -> str:
    """Собрать токен из Base32-тела без padding."""
    grouped = "-".join(body[index:index + 5] for index in range(0, len(body), 5))
    return f"ASB1-{grouped}"


def _swap_char(token: str, index: int) -> str:
    """Заменить один символ Base32-тела на следующий по алфавиту."""
    body = _body(token)
    replacement = TOKEN_ALPHABET[(TOKEN_ALPHABET.index(body[index]) + 1) % len(TOKEN_ALPHABET)]
    return _token_from_body(body[:index] + replacement + body[index + 1:])


def _run_cli(script: str, *args: str) -> subprocess.CompletedProcess:
    """Запустить CLI-скрипт из папки tools подпроцессом."""
    return subprocess.run(  # noqa: S603 - запускаем собственные скрипты из tools/
        [sys.executable, str(ROOT / "tools" / script), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _token_from_output(stdout: str) -> str:
    """Извлечь токен из строки «Токен: ...» в выводе CLI."""
    for line in stdout.splitlines():
        if line.startswith("Токен:"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"в выводе CLI нет токена:\n{stdout}")


# --- 1. Выпуск, проверка и привязка к компьютеру ---------------------------


def test_round_trip_unbound_license(keypair: tuple[str, str]) -> None:
    """Непривязанный токен выпускается и проверяется, поля переносятся верно."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=1, now=NOW)
    assert token.startswith("ASB1-")
    assert normalize_token(token) == token
    lic = verify_token(token, {1: public_pem}, now=NOW)
    assert (lic.version, lic.plan, lic.key_id, lic.serial) == (1, 1, 1, 1)
    assert lic.expires == int(NOW.timestamp()) + PLAN_DAYS[1] * DAY
    assert lic.machine_hash == UNBOUND_MACHINE_HASH
    assert lic.bound_to_machine is False
    assert lic.matches_machine(b"\x11" * 8) is True
    assert lic.matches_machine(None) is True
    assert lic.is_expired(now=NOW) is False
    assert lic.plan_name == "1 месяц"
    assert lic.expires_at == datetime.fromtimestamp(lic.expires, tz=UTC)


def test_payload_layout_is_19_bytes(keypair: tuple[str, str]) -> None:
    """Payload — ровно 19 байт big-endian, подпись — ровно 64 байта."""
    private_pem, _ = keypair
    token = issue_token(
        private_pem,
        plan=12,
        key_id=5,
        serial=7,
        machine_hash=b"\x01" * 8,
        days=10,
        now=NOW,
    )
    body = _body(token)
    raw = base64.b32decode(body + "=" * ((-len(body)) % 8))
    assert len(raw) == 83
    assert len(raw[19:]) == 64
    version, plan, key_id, expires, machine_hash, serial = struct.unpack(">BBBI8sI", raw[:19])
    assert (version, plan, key_id, expires, machine_hash, serial) == (
        1,
        12,
        5,
        int(NOW.timestamp()) + 10 * DAY,
        b"\x01" * 8,
        7,
    )


def test_bound_license_matches_only_same_machine(keypair: tuple[str, str]) -> None:
    """Привязанный токен проходит только с тем же machine_hash."""
    private_pem, public_pem = keypair
    machine_hash = machine_hash8("salt-a")
    token = issue_token(private_pem, plan=3, machine_hash=machine_hash, now=NOW)
    lic = verify_token(token, {1: public_pem}, machine_hash=machine_hash, now=NOW)
    assert lic.bound_to_machine is True
    assert lic.machine_hash == machine_hash
    assert lic.matches_machine(machine_hash) is True
    assert lic.matches_machine(None) is False
    with pytest.raises(LicenseError, match="другому компьютеру"):
        verify_token(token, {1: public_pem}, machine_hash=machine_hash8("salt-b"), now=NOW)
    with pytest.raises(LicenseError):
        verify_token(token, {1: public_pem}, machine_hash=UNBOUND_MACHINE_HASH, now=NOW)
    with pytest.raises(LicenseError, match="machine_hash"):
        verify_token(token, {1: public_pem}, now=NOW)


# --- 2. Истёкший токен -----------------------------------------------------


def test_expired_license_is_rejected(keypair: tuple[str, str]) -> None:
    """Истёкший токен не проходит проверку, is_expired это подтверждает."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=1, days=1, now=NOW)
    lic = verify_token(token, {1: public_pem}, now=NOW)
    assert lic.is_expired(now=NOW) is False
    assert lic.is_expired(now=NOW + timedelta(days=2)) is True
    with pytest.raises(LicenseError, match="истёк"):
        verify_token(token, {1: public_pem}, now=NOW + timedelta(days=2))


def test_license_expires_exactly_at_boundary(keypair: tuple[str, str]) -> None:
    """В сам момент истечения срок уже не действует, секундой раньше — действует."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=1, days=30, now=NOW)
    moment = NOW + timedelta(days=30)
    before = verify_token(token, {1: public_pem}, now=moment - timedelta(seconds=1))
    assert before.is_expired(now=moment - timedelta(seconds=1)) is False
    with pytest.raises(LicenseError, match="истёк"):
        verify_token(token, {1: public_pem}, now=moment)


# --- 3. Подделки -----------------------------------------------------------


def test_tampered_payload_byte_is_rejected(keypair: tuple[str, str]) -> None:
    """Изменённый байт payload ломает подпись."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=1, now=NOW)
    tampered = _swap_char(token, 16)  # в области payload (machine_hash)
    assert tampered != token
    with pytest.raises(LicenseError, match="Подпись"):
        verify_token(tampered, {1: public_pem}, now=NOW)


def test_tampered_signature_is_rejected(keypair: tuple[str, str]) -> None:
    """Изменённый байт подписи отклоняется."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=1, now=NOW)
    tampered = _swap_char(token, 100)  # в области подписи
    with pytest.raises(LicenseError, match="Подпись"):
        verify_token(tampered, {1: public_pem}, now=NOW)


def test_truncated_token_is_rejected(keypair: tuple[str, str]) -> None:
    """Обрезанный токен не проходит по длине."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=1, now=NOW)
    with pytest.raises(LicenseError, match="длина"):
        verify_token(token[:-20], {1: public_pem}, now=NOW)


@pytest.mark.parametrize(
    "garbage",
    ["", "   ", "ASB1-", "ASB1-11111-11111", "не-токен", "ASB1-!!!!!", "ASB1-ZZZZZ", "x" * 40],
)
def test_garbage_token_is_rejected(garbage: str, keypair: tuple[str, str]) -> None:
    """Мусорные строки всегда дают LicenseError."""
    _, public_pem = keypair
    with pytest.raises(LicenseError):
        verify_token(garbage, {1: public_pem}, now=NOW)
    with pytest.raises(LicenseError):
        normalize_token(garbage)


def test_wrong_public_key_is_rejected(keypair: tuple[str, str], other_public_pem: str) -> None:
    """Токен, подписанный другим ключом, не проходит проверку."""
    private_pem, _ = keypair
    token = issue_token(private_pem, plan=1, now=NOW)
    with pytest.raises(LicenseError, match="Подпись"):
        verify_token(token, {1: other_public_pem}, now=NOW)


def test_unknown_key_id_is_rejected(keypair: tuple[str, str]) -> None:
    """Неизвестный key_id отклоняется до проверки подписи."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=1, key_id=7, now=NOW)
    with pytest.raises(LicenseError, match="еизвестный идентификатор"):
        verify_token(token, {1: public_pem}, now=NOW)
    with pytest.raises(LicenseError):
        verify_token(token, {}, now=NOW)


def test_invalid_key_material_is_rejected(keypair: tuple[str, str]) -> None:
    """Некорректные ключи дают LicenseError, а не падение."""
    private_pem, _ = keypair
    with pytest.raises(LicenseError):
        issue_token("not-a-key", plan=1, now=NOW)
    token = issue_token(private_pem, plan=1, now=NOW)
    for bad_key in ("not-a-key", 42, b"too-short"):
        with pytest.raises(LicenseError):
            verify_token(token, {1: bad_key}, now=NOW)


# --- 4. Нормализация -------------------------------------------------------


def test_normalization_accepts_lowercase_spaces_and_extra_dashes(keypair: tuple[str, str]) -> None:
    """Регистр, пробелы, лишние дефисы и padding не меняют токен."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=6, now=NOW)
    messy = "  " + token.lower().replace("-", " - ") + "\n"
    assert normalize_token(messy) == token
    assert normalize_token(token.lower() + "===") == token
    assert normalize_token(" " + token.replace("-", "") + " ") == token
    lic = verify_token(messy, {1: public_pem}, now=NOW)
    assert lic.plan == 6
    assert verify_token(token.replace("-", " "), {1: public_pem}, now=NOW).plan == 6


def test_normalization_rejects_bad_characters(keypair: tuple[str, str]) -> None:
    """Символы вне Base32-алфавита отклоняются."""
    private_pem, _ = keypair
    token = issue_token(private_pem, plan=1, now=NOW)
    with pytest.raises(LicenseError, match="Недопустимые символы"):
        normalize_token(token.replace("-", "-1", 1))
    with pytest.raises(LicenseError, match="Недопустимые символы"):
        normalize_token("ASB1-0AAAA")


# --- 5. Тарифы, serial и key_id -------------------------------------------


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("month", 1),
        ("1", 1),
        ("1 месяц", 1),
        ("3month", 3),
        ("6month", 6),
        ("year", 12),
        ("YEAR", 12),
        ("1 год", 12),
        ("master", 250),
        ("dev", 250),
        ("unlimited", 255),
        ("бессрочно", 255),
    ],
)
def test_plan_from_name(name: str, code: int) -> None:
    """Названия и алиасы тарифов переводятся в коды."""
    assert plan_from_name(name) == code


def test_plan_tables() -> None:
    """Таблицы сроков и названий соответствуют спецификации."""
    assert PLAN_DAYS == {1: 30, 3: 90, 6: 180, 12: 365, 250: 36500, 255: 36500}
    assert PLAN_NAMES[1] == "1 месяц"
    assert PLAN_NAMES[3] == "3 месяца"
    assert PLAN_NAMES[6] == "6 месяцев"
    assert PLAN_NAMES[12] == "1 год"
    assert PLAN_NAMES[250] == "мастер (dev)"
    assert PLAN_NAMES[255] == "бессрочно"


def test_plan_from_name_rejects_unknown() -> None:
    """Неизвестное название тарифа — ошибка."""
    for bad in ("", "   ", "вечный", "99"):
        with pytest.raises(LicenseError):
            plan_from_name(bad)


def test_plan_days_are_used_by_default(keypair: tuple[str, str]) -> None:
    """Срок по умолчанию берётся из PLAN_DAYS для каждого тарифа."""
    private_pem, public_pem = keypair
    for plan, days in PLAN_DAYS.items():
        token = issue_token(private_pem, plan=plan, now=NOW)
        lic = verify_token(token, {1: public_pem}, now=NOW)
        assert lic.plan == plan
        assert lic.plan_name == PLAN_NAMES[plan]
        assert lic.expires == min(int(NOW.timestamp()) + days * DAY, 0xFFFFFFFF)


def test_unlimited_plan_is_clamped_to_u32_max(keypair: tuple[str, str], capsys) -> None:
    """36500 дней не влезают в u32, поэтому срок ограничивается 2106-02-07."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=255, now=NOW)
    assert "Предупреждение" in capsys.readouterr().err
    lic = verify_token(token, {1: public_pem}, now=NOW)
    assert lic.expires == 0xFFFFFFFF
    assert lic.plan_name == "бессрочно"
    assert lic.is_expired(now=NOW + timedelta(days=3650)) is False


def test_serial_and_key_id_are_transferred(keypair: tuple[str, str]) -> None:
    """serial и key_id переносятся в токен и обратно."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=12, key_id=9, serial=424242, now=NOW)
    lic = verify_token(token, {9: public_pem}, now=NOW)
    assert lic.key_id == 9
    assert lic.serial == 424242


def test_issue_token_validates_arguments(keypair: tuple[str, str]) -> None:
    """Некорректные plan/serial/key_id/machine_hash отклоняются."""
    private_pem, _ = keypair
    with pytest.raises(LicenseError):
        issue_token(private_pem, plan=99, now=NOW)
    with pytest.raises(LicenseError):
        issue_token(private_pem, plan="нет такого", now=NOW)
    with pytest.raises(LicenseError):
        issue_token(private_pem, plan=1, key_id=300, now=NOW)
    with pytest.raises(LicenseError):
        issue_token(private_pem, plan=1, serial=-1, now=NOW)
    with pytest.raises(LicenseError):
        issue_token(private_pem, plan=1, machine_hash=b"\x00" * 3, now=NOW)
    with pytest.raises(LicenseError):
        issue_token(private_pem, plan=1, days=1.5, now=NOW)


def test_raw_hex_and_base64_keys_are_supported() -> None:
    """«Сырые» 32-байтные ключи принимаются в hex и base64."""
    key, _, public_pem = _make_keypair()
    private_raw = key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_raw = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    token_hex = issue_token(private_raw.hex(), plan=1, now=NOW)
    token_b64 = issue_token(base64.b64encode(private_raw).decode("ascii"), plan=1, now=NOW)
    assert token_hex == token_b64
    assert verify_token(token_hex, {1: public_raw}, now=NOW).plan == 1
    assert verify_token(token_hex, {1: public_raw.hex()}, now=NOW).plan == 1
    assert verify_token(token_hex, {1: base64.b64encode(public_raw).decode("ascii")}, now=NOW).plan == 1
    assert verify_token(token_hex, {1: public_pem}, now=NOW).plan == 1


# --- 6. Отпечаток компьютера ----------------------------------------------


def test_machine_fingerprint_is_stable_hex() -> None:
    """Отпечаток стабилен внутри процесса и выглядит как 64 hex-символа."""
    first = machine_fingerprint()
    assert FINGERPRINT_HEX_RE.match(first)
    assert machine_fingerprint() == first


def test_machine_fingerprint_is_stable_across_processes() -> None:
    """Отпечаток совпадает в двух независимых подпроцессах."""
    code = "import asb.licensing.machine as m; print(m.machine_fingerprint())"
    outputs = []
    for _ in range(2):
        result = subprocess.run(  # noqa: S603 - запускаем sys.executable с нашим кодом
            [sys.executable, "-c", code],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        outputs.append(result.stdout.strip().splitlines()[-1])
    assert outputs[0] == outputs[1] == machine_fingerprint()


def test_machine_code_format() -> None:
    """Короткий код — 16 символов Base32 в четырёх группах."""
    code = machine_code()
    assert MACHINE_CODE_RE.match(code)
    assert machine_code() == code


def test_machine_hash8_is_deterministic_and_salt_dependent() -> None:
    """machine_hash8 стабилен и зависит от соли."""
    assert machine_hash8("") == machine_hash8("")
    assert len(machine_hash8("salt")) == 8
    assert machine_hash8("salt-a") != machine_hash8("salt-b")


# --- 7. Файл лицензии и триал ---------------------------------------------


def test_save_load_and_clear_license_file(tmp_path: Path, keypair: tuple[str, str]) -> None:
    """Лицензия сохраняется, читается и удаляется."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=1, machine_hash=machine_hash8("salt"), now=NOW)
    lic = verify_token(token, {1: public_pem}, machine_hash=machine_hash8("salt"), now=NOW)
    path = tmp_path / "license.json"
    assert load_license_file(path) is None
    save_license_file(path, token, lic)
    data = load_license_file(path)
    assert data is not None
    assert data["token"] == token
    assert data["plan"] == 1
    assert data["machine_hash"] == machine_hash8("salt").hex()
    assert data["bound_to_machine"] is True
    assert json.loads(path.read_text(encoding="utf-8")) == data
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    clear_license_file(path)
    assert not path.exists()
    clear_license_file(path)


def test_load_license_file_handles_broken_files(tmp_path: Path, capsys) -> None:
    """Пустой, повреждённый и безтокенный файл дают None с предупреждением."""
    broken = tmp_path / "broken.json"
    broken.write_text("{не json", encoding="utf-8")
    assert load_license_file(broken) is None
    empty = tmp_path / "empty.json"
    empty.write_text("", encoding="utf-8")
    assert load_license_file(empty) is None
    no_token = tmp_path / "no_token.json"
    no_token.write_text('{"plan": 1}', encoding="utf-8")
    assert load_license_file(no_token) is None
    assert "Предупреждение" in capsys.readouterr().err


def test_save_license_file_validates_arguments(tmp_path: Path, keypair: tuple[str, str]) -> None:
    """Пустой токен и не-License отклоняются."""
    private_pem, public_pem = keypair
    token = issue_token(private_pem, plan=1, now=NOW)
    lic = verify_token(token, {1: public_pem}, now=NOW)
    with pytest.raises(ValueError):
        save_license_file(tmp_path / "a.json", "   ", lic)
    with pytest.raises(TypeError):
        save_license_file(tmp_path / "a.json", token, {"plan": 1})


def test_trial_start_creates_both_files_and_is_idempotent(tmp_path: Path) -> None:
    """start() пишет оба файла и не перезаписывает уже известную дату старта."""
    first, second = tmp_path / "a", tmp_path / "b"
    started = TrialStore([first, second], trial_days=3, now=NOW).start()
    assert started.start == NOW
    assert started.days_left == 3
    assert started.active is True
    assert (first / "trial.json").exists()
    assert (second / "trial.json").exists()
    again = TrialStore([first, second], trial_days=3, now=NOW + timedelta(hours=1)).start()
    assert again.start == NOW
    assert again.days_left == 3


def test_trial_status_does_not_start_trial(tmp_path: Path) -> None:
    """status() до start() показывает полный триал и не создаёт файлы."""
    first, second = tmp_path / "a", tmp_path / "b"
    status = TrialStore([first, second], trial_days=3, now=NOW).status()
    assert status.active is True
    assert status.days_left == 3
    assert not (first / "trial.json").exists()
    assert not (second / "trial.json").exists()


def test_trial_survives_deleting_one_file(tmp_path: Path) -> None:
    """Удаление одного файла не сбрасывает и не продлевает триал."""
    first, second = tmp_path / "a", tmp_path / "b"
    TrialStore([first, second], trial_days=3, now=NOW).start()
    (first / "trial.json").unlink()
    status = TrialStore([first, second], trial_days=3, now=NOW + timedelta(days=1)).status()
    assert status.start == NOW
    assert status.days_left == 2
    assert status.active is True
    assert (first / "trial.json").exists()  # файл восстановлен


def test_trial_clock_rollback_does_not_extend(tmp_path: Path) -> None:
    """Перевод часов назад не увеличивает days_left (монотонный last_seen)."""
    paths = [tmp_path / "a", tmp_path / "b"]
    TrialStore(paths, trial_days=3, now=NOW).start()
    rolled_back = TrialStore(paths, trial_days=3, now=NOW - timedelta(days=5)).status()
    assert rolled_back.days_left == 3
    assert rolled_back.last_seen == NOW
    forward = TrialStore(paths, trial_days=3, now=NOW + timedelta(days=1)).status()
    assert forward.days_left == 2
    back_again = TrialStore(paths, trial_days=3, now=NOW - timedelta(days=5)).status()
    assert back_again.days_left == 2
    assert back_again.last_seen == NOW + timedelta(days=1)


def test_trial_expires_after_three_days(tmp_path: Path) -> None:
    """По истечении трёх дней триал неактивен."""
    paths = [tmp_path / "a", tmp_path / "b"]
    TrialStore(paths, trial_days=3, now=NOW).start()
    almost = TrialStore(paths, trial_days=3, now=NOW + timedelta(days=2, hours=23)).status()
    assert almost.days_left == 1
    assert almost.active is True
    expired = TrialStore(paths, trial_days=3, now=NOW + timedelta(days=3)).status()
    assert expired.days_left == 0
    assert expired.active is False
    long_after = TrialStore(paths, trial_days=3, now=NOW + timedelta(days=30)).status()
    assert long_after.active is False
    assert long_after.days_left == 0


def test_trial_custom_length_and_validation(tmp_path: Path) -> None:
    """Длина триала настраивается, некорректные аргументы отклоняются."""
    paths = [tmp_path / "a", tmp_path / "b"]
    TrialStore(paths, trial_days=1, now=NOW).start()
    assert TrialStore(paths, trial_days=1, now=NOW + timedelta(hours=12)).status().active is True
    assert TrialStore(paths, trial_days=1, now=NOW + timedelta(days=1)).status().active is False
    with pytest.raises(ValueError):
        TrialStore([], trial_days=3, now=NOW)
    with pytest.raises(ValueError):
        TrialStore(paths, trial_days=-1, now=NOW)


# --- 8. CLI-инструменты ----------------------------------------------------


def test_gen_master_keypair_cli(tmp_path: Path) -> None:
    """Генератор создаёт ключи с правами 0600 и не перезаписывает их."""
    out_dir = tmp_path / "keys"
    result = _run_cli("gen_master_keypair.py", "--out-dir", str(out_dir))
    assert result.returncode == 0, result.stderr
    private_path = out_dir / "master_private.pem"
    public_path = out_dir / "master_public.pem"
    assert private_path.exists()
    assert public_path.exists()
    assert "key_id: 1" in result.stdout
    assert re.search(r"[0-9a-f]{64}", result.stdout)
    assert "НЕ КОММИТЬ" in result.stdout
    if os.name != "nt":
        assert private_path.stat().st_mode & 0o777 == 0o600
    again = _run_cli("gen_master_keypair.py", "--out-dir", str(out_dir))
    assert again.returncode == 1
    assert "уже существуют" in again.stderr
    token = issue_token(private_path.read_text(encoding="utf-8"), plan=1, now=NOW)
    assert verify_token(token, {1: public_path.read_text(encoding="utf-8")}, now=NOW).plan == 1


def test_issue_key_cli_binds_to_fingerprint(tmp_path: Path, keypair: tuple[str, str]) -> None:
    """CLI выпускает привязанный ключ; привязка совпадает с приложением (binding_for_code)."""
    private_pem, public_pem = keypair
    private_path = tmp_path / "master_private.pem"
    public_path = tmp_path / "master_public.pem"
    private_path.write_text(private_pem, encoding="utf-8")
    public_path.write_text(public_pem, encoding="utf-8")
    salt = "audit-salt"
    fingerprint = machine_fingerprint()
    result = _run_cli(
        "issue_key.py",
        "--private-key", str(private_path),
        "--public-key", str(public_path),
        "--plan", "year",
        "--machine", fingerprint,
        "--salt", salt,
        "--serial", "7",
        "--key-id", "3",
        "--now", "2026-01-01T12:00:00Z",
    )
    assert result.returncode == 0, result.stderr
    token = _token_from_output(result.stdout)
    # приложение считает привязку от короткого кода компьютера (см. binding_for_code)
    expected_hash = binding_for_code(code_from_fingerprint(fingerprint))
    lic = verify_token(token, {3: public_pem}, machine_hash=expected_hash, now=NOW)
    assert (lic.plan, lic.key_id, lic.serial) == (12, 3, 7)
    assert lic.expires == int(NOW.timestamp()) + PLAN_DAYS[12] * DAY
    assert lic.bound_to_machine is True
    assert "Самопроверка" in result.stdout
    assert "1 год" in result.stdout


def test_issue_key_cli_unbound_and_short_code(tmp_path: Path, keypair: tuple[str, str]) -> None:
    """CLI выпускает непривязанный ключ, а короткий код принимает с предупреждением."""
    private_pem, public_pem = keypair
    private_path = tmp_path / "master_private.pem"
    public_path = tmp_path / "master_public.pem"
    private_path.write_text(private_pem, encoding="utf-8")
    public_path.write_text(public_pem, encoding="utf-8")
    unbound = _run_cli(
        "issue_key.py",
        "--private-key", str(private_path),
        "--public-key", str(public_path),
        "--plan", "month",
        "--now", "2026-01-01T12:00:00Z",
    )
    assert unbound.returncode == 0, unbound.stderr
    token = _token_from_output(unbound.stdout)
    lic = verify_token(token, {1: public_pem}, now=NOW)
    assert lic.bound_to_machine is False
    assert lic.plan == 1
    code = machine_code()
    short = _run_cli(
        "issue_key.py",
        "--private-key", str(private_path),
        "--plan", "6month",
        "--machine", code,
        "--salt", "s",
        "--now", "2026-01-01T12:00:00Z",
    )
    assert short.returncode == 0, short.stderr
    expected = binding_for_code(code)
    short_token = _token_from_output(short.stdout)
    assert verify_token(short_token, {1: public_pem}, machine_hash=expected, now=NOW).plan == 6
    # «Предупреждение» о несогласованной привязке больше не выводится: код — штатный способ привязки
    assert code in short.stdout


def test_issue_key_cli_rejects_bad_machine_and_key(tmp_path: Path, keypair: tuple[str, str]) -> None:
    """Некорректные --machine и --private-key дают код возврата 1."""
    private_pem, _ = keypair
    private_path = tmp_path / "master_private.pem"
    private_path.write_text(private_pem, encoding="utf-8")
    bad_machine = _run_cli(
        "issue_key.py",
        "--private-key", str(private_path),
        "--plan", "month",
        "--machine", "кривой-код",
    )
    assert bad_machine.returncode == 1
    assert "Ошибка" in bad_machine.stderr
    missing_key = _run_cli(
        "issue_key.py",
        "--private-key", str(tmp_path / "нет-такого.pem"),
        "--plan", "month",
    )
    assert missing_key.returncode == 1
    assert "Ошибка" in missing_key.stderr
