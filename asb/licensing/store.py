# Код на русском: кириллица в строках и докстрингах не является «неоднозначными» символами.
# ruff: noqa: RUF001, RUF002, RUF003, RUF100
"""Хранение лицензионного файла и устойчивого пробного периода ASB.

Лицензия хранится отдельным JSON-файлом (атомарная запись, права 0600),
а дата старта триала дублируется в несколько папок, чтобы удаление одного
файла не сбрасывало отсчёт и перевод часов назад не продлевал триал.
"""

from __future__ import annotations

import json
import math
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from asb.licensing.tokens import UTC, License

CONFIG_FILE_MODE = 0o600
TRIAL_FILE_NAME = "trial.json"
TRIAL_VERSION = 1
_SECONDS_PER_DAY = 86400


@dataclass(frozen=True)
class TrialStatus:
    """Состояние пробного периода."""

    start: datetime
    last_seen: datetime
    days_left: int
    active: bool


def _as_utc(value: datetime | None) -> datetime:
    """Привести момент времени к UTC; ``None`` означает «сейчас»."""
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _warn(message: str) -> None:
    """Напечатать предупреждение в stderr."""
    print(f"Предупреждение: {message}", file=sys.stderr)


def _atomic_write_json(path: Path, payload: dict) -> None:
    """Атомарно записать JSON, выставив права 0600 (по возможности)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp_path, CONFIG_FILE_MODE)
    except OSError:
        pass
    os.replace(tmp_path, path)


def load_license_file(path) -> dict | None:
    """Прочитать файл лицензии.

    Возвращает словарь с полями лицензии либо ``None``, если файла нет или он
    повреждён (с предупреждением в stderr).
    """
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        _warn(f"не удалось прочитать файл лицензии {file_path}: {exc}")
        return None
    if not text.strip():
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        _warn(f"файл лицензии {file_path} повреждён: {exc}")
        return None
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token.strip():
        _warn(f"файл лицензии {file_path} не содержит корректного токена.")
        return None
    return data


def save_license_file(path, token: str, lic: License) -> None:
    """Сохранить токен и разобранные поля лицензии в файл."""
    if not isinstance(token, str) or not token.strip():
        raise ValueError("Токен лицензии не может быть пустым.")
    if not isinstance(lic, License):
        raise TypeError("Ожидается объект License из asb.licensing.tokens.")
    payload = {
        "version": lic.version,
        "token": token.strip(),
        "plan": lic.plan,
        "plan_name": lic.plan_name,
        "key_id": lic.key_id,
        "serial": lic.serial,
        "expires": lic.expires,
        "expires_at": lic.expires_at.isoformat(),
        "machine_hash": lic.machine_hash.hex(),
        "bound_to_machine": lic.bound_to_machine,
        "saved_at": datetime.now(UTC).isoformat(),
    }
    _atomic_write_json(Path(path), payload)


def clear_license_file(path) -> None:
    """Удалить файл лицензии, если он существует (повторный вызов безопасен)."""
    file_path = Path(path)
    try:
        file_path.unlink(missing_ok=True)
    except OSError as exc:
        _warn(f"не удалось удалить файл лицензии {file_path}: {exc}")


def _parse_datetime(value) -> datetime:
    """Разобрать ISO-строку даты из файла триала."""
    if not isinstance(value, str):
        raise TypeError("ожидается ISO-строка с датой")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    return _as_utc(datetime.fromisoformat(text))


class TrialStore:
    """Устойчивый пробный период.

    Дата старта и отметка ``last_seen`` пишутся в каждый из переданных путей
    (папка — файл ``trial.json`` внутри неё; путь с расширением считается
    файлом). При чтении берётся самая ранняя известная дата старта и самая
    поздняя отметка ``last_seen``, поэтому:

    * удаление одного файла не сбрасывает триал (файл ещё и восстанавливается);
    * перевод часов назад не увеличивает ``days_left``: опорным моментом
      служит максимум из текущего времени и сохранённого ``last_seen``.

    ``now`` в конструкторе фиксирует текущий момент (удобно для тестов); если
    он не задан, время берётся из системы при каждом вызове.
    """

    def __init__(self, paths: list[Path], trial_days: int = 3, now: datetime | None = None) -> None:
        if not paths:
            raise ValueError("Нужен хотя бы один путь для хранения состояния триала.")
        self._paths = [Path(item) for item in paths]
        self._trial_days = int(trial_days)
        if self._trial_days < 0:
            raise ValueError("Количество дней триала не может быть отрицательным.")
        self._fixed_now = _as_utc(now) if now is not None else None

    def status(self) -> TrialStatus:
        """Вернуть состояние триала, обновив монотонную отметку ``last_seen``.

        Если ни одного файла ещё нет, триал считается доступным целиком, но
        файлы не создаются — отсчёт начинается только в :meth:`start`.
        """
        now = self._now()
        records = self._read_records()
        if records:
            start = min(record[0] for record in records)
            reference = max(now, max(record[1] for record in records))
            self._write(start, reference)
        else:
            start = now
            reference = now
        return self._build_status(start, reference)

    def start(self) -> TrialStatus:
        """Идемпотентно начать триал: записать дату старта, если её ещё нигде нет."""
        now = self._now()
        records = self._read_records()
        if records:
            start = min(record[0] for record in records)
            reference = max(now, max(record[1] for record in records))
        else:
            start = now
            reference = now
        self._write(start, reference)
        return self._build_status(start, reference)

    def _now(self) -> datetime:
        """Текущий момент (зафиксированный в конструкторе либо системный)."""
        return self._fixed_now if self._fixed_now is not None else datetime.now(UTC)

    def _files(self) -> list[Path]:
        """Список файлов триала для всех переданных путей."""
        return [item if item.suffix else item / TRIAL_FILE_NAME for item in self._paths]

    def _read_records(self) -> list[tuple[datetime, datetime]]:
        """Прочитать все доступные записи ``(start, last_seen)``."""
        records: list[tuple[datetime, datetime]] = []
        for file_path in self._files():
            try:
                text = file_path.read_text(encoding="utf-8")
            except (FileNotFoundError, OSError):
                continue
            try:
                data = json.loads(text)
                start = _parse_datetime(data["start"])
                last_seen = _parse_datetime(data.get("last_seen", data["start"]))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                _warn(f"файл триала {file_path} повреждён и будет перезаписан.")
                continue
            records.append((start, last_seen))
        return records

    def _write(self, start: datetime, last_seen: datetime) -> None:
        """Записать состояние триала во все места."""
        payload = {
            "version": TRIAL_VERSION,
            "start": start.isoformat(),
            "last_seen": last_seen.isoformat(),
        }
        for file_path in self._files():
            try:
                _atomic_write_json(file_path, payload)
            except OSError as exc:
                _warn(f"не удалось записать файл триала {file_path}: {exc}")

    def _build_status(self, start: datetime, reference: datetime) -> TrialStatus:
        """Собрать :class:`TrialStatus` относительно опорного момента."""
        elapsed = max(0.0, (reference - start).total_seconds())
        remaining = self._trial_days * _SECONDS_PER_DAY - elapsed
        if remaining > 0:
            return TrialStatus(
                start=start,
                last_seen=reference,
                days_left=math.ceil(remaining / _SECONDS_PER_DAY),
                active=True,
            )
        return TrialStatus(start=start, last_seen=reference, days_left=0, active=False)
