"""Лицензирование: офлайн-ключи Ed25519, совместимость со старой схемой, триал.

Ключевые решения (по итогам аудита):
* проверка лицензии НЕ ходит в сеть на каждый запрос — сеть нужна только в момент
  активации и при плановом обновлении списка старых ключей (кеш 24 часа, офлайн-грейс);
* привязка к компьютеру считается по КОРОТКОМУ КОДУ, который видит пользователь,
  поэтому ключ можно выпустить, не зная внутреннего отпечатка машины;
* старая схема (мастер-пример и список ключей на GitHub) продолжает работать —
  «старые примеры» не тронуты, но включаются флагом ASB_LEGACY_KEYS.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from ..licensing.machine import binding_for_code, machine_code
from ..licensing.store import TrialStore, clear_license_file, load_license_file, save_license_file
from ..licensing.tokens import LicenseError, verify_token

log = logging.getLogger("asb.license")

# Прежняя схема (примеры из первой версии) — оставлены как есть для совместимости.
LEGACY_MASTER_KEY = "ASB-MASTER-ISHIRA-LAB"
LEGACY_KEY_URL = "https://raw.githubusercontent.com/sima-lang/ILBkeys/main/KEY"
CACHE_TTL_HOURS = 24
OFFLINE_GRACE_DAYS = 30
TRIAL_CACHE_SECONDS = 60
NEW_TOKEN_RE = re.compile(r"^ASB1", re.IGNORECASE)
UNBOUND = b"\x00" * 8

LEGACY_PLAN_DAYS = (("3MONTH", 90), ("6MONTH", 180), ("YEAR", 365), ("MASTER", 99999))


def legacy_days(key: str) -> int:
    upper = key.upper()
    for marker, days in LEGACY_PLAN_DAYS:
        if marker in upper:
            return days
    return 30


def migrate_legacy_trial_files(paths: list[Path]) -> None:
    """Перенести старый формат метки триала (``start_date``) в новый (``start``/``last_seen``).

    Без этого обновление приложения обнуляло бы уже начатый пробный период.
    """
    for path in paths:
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or "start" in data:
            continue
        legacy_start = data.get("start_date")
        if not isinstance(legacy_start, str) or not legacy_start:
            continue
        try:
            datetime.fromisoformat(legacy_start)
        except ValueError:
            continue
        payload = {"version": 1, "start": legacy_start, "last_seen": legacy_start}
        try:
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            log.info("Метка триала %s перенесена в новый формат (старт %s)", path, legacy_start)
        except OSError as exc:  # pragma: no cover
            log.warning("Не удалось перенести метку триала %s: %s", path, exc)


class KeyListCache:
    """Кеш списка старых ключей: сеть только при обновлении, при сбое — прошлый список."""

    def __init__(self, path: Path, url: str, ttl_hours: int = CACHE_TTL_HOURS,
                 grace_days: int = OFFLINE_GRACE_DAYS) -> None:
        self.path = path
        self.url = url
        self.ttl = timedelta(hours=ttl_hours)
        self.grace = timedelta(days=grace_days)
        self._memory: dict[str, Any] | None = None

    def _load(self) -> dict[str, Any] | None:
        if self._memory is not None:
            return self._memory
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
            return None
        self._memory = data
        return data

    def _save(self, keys: list[str]) -> dict[str, Any]:
        data = {"fetched_at": datetime.now().isoformat(timespec="seconds"), "keys": keys}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:  # pragma: no cover
            log.warning("Не удалось сохранить кеш ключей: %s", exc)
        self._memory = data
        return data

    def fetched_at(self) -> datetime | None:
        data = self._load()
        if not data:
            return None
        try:
            return datetime.fromisoformat(str(data.get("fetched_at")))
        except ValueError:
            return None

    def cached(self, *, allow_stale: bool = True) -> list[str]:
        data = self._load()
        if not data:
            return []
        fetched = self.fetched_at() or datetime.min
        if not allow_stale and datetime.now() - fetched > self.ttl:
            return []
        if datetime.now() - fetched > self.grace:
            log.warning("Кеш списка ключей старше %s дней — считаю недействительным", self.grace.days)
            return []
        return [str(k).strip().upper() for k in data["keys"] if str(k).strip()]

    def refresh(self, *, force: bool = False) -> list[str]:
        """Обновить список из сети. При ошибке возвращает прошлый кеш (офлайн-грейс)."""
        if not self.url:
            return self.cached()
        fetched = self.fetched_at()
        if not force and fetched and datetime.now() - fetched <= self.ttl:
            return self.cached()
        try:
            response = requests.get(self.url, timeout=5)
            if response.status_code == 200:
                keys = [line.strip().upper() for line in response.text.splitlines() if line.strip()]
                self._save(keys)
                log.info("Список старых ключей обновлён: %s ключей", len(keys))
                return keys
            log.warning("Список ключей недоступен: HTTP %s", response.status_code)
        except Exception as exc:  # noqa: BLE001 - сеть может отсутствовать
            log.info("Список ключей недоступен (%s) — использую кеш", exc)
        return self.cached()


@dataclass
class TrialStatus:
    start: datetime | None
    days_left: int
    active: bool


class LicenseService:
    """Состояние лицензии/триала и активация ключом."""

    def __init__(self, settings) -> None:
        self.settings = settings
        migrate_legacy_trial_files(settings.trial_paths())
        self._cache = KeyListCache(settings.instance_dir / ".keylist_cache.json", settings.revoke_url
                                   or (LEGACY_KEY_URL if settings.allow_legacy_keys else ""))
        self._trial = TrialStore(settings.trial_paths(), trial_days=settings.trial_days)
        self._trial_cached: TrialStatus | None = None
        self._trial_checked_at: datetime | None = None

    # ---------- отпечаток машины ----------

    def machine_code(self) -> str:
        return machine_code()

    def binding(self) -> bytes:
        return binding_for_code(self.machine_code())

    # ---------- состояние ----------

    def stored(self) -> dict | None:
        """Содержимое license.key: новый формат (token) или старый (key/expires)."""
        path = self.settings.license_file
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("Файл лицензии %s повреждён: %s", path, exc)
            return None
        if not isinstance(raw, dict):
            return None
        if raw.get("token"):
            return load_license_file(path) or raw
        return raw if raw.get("key") else None

    def trial(self) -> TrialStatus:
        """Состояние триала. Пишем на диск не чаще раза в минуту, статус кешируем."""
        now = datetime.now()
        if (
            self._trial_cached is not None
            and self._trial_checked_at is not None
            and (now - self._trial_checked_at).total_seconds() < TRIAL_CACHE_SECONDS
        ):
            return self._trial_cached
        # start() идемпотентен: фиксирует дату старта при первом обращении и обновляет last_seen
        status = self._trial.start()
        self._trial_cached = TrialStatus(start=status.start, days_left=status.days_left, active=status.active)
        self._trial_checked_at = now
        return self._trial_cached

    def activated(self) -> bool:
        data = self.stored()
        if not data:
            return False
        token = str(data.get("token") or "").strip()
        if token:
            try:
                license_info = verify_token(
                    token, self.settings.license_public_keys, machine_hash=self.binding()
                )
            except LicenseError as exc:
                log.info("Ключ в license.key недействителен: %s", exc)
                return False
            return not license_info.is_expired()
        # совместимость со старой схемой: {"key": "...", "expires": "..."}
        key = str(data.get("key") or "").strip().upper()
        if not key or not self.settings.allow_legacy_keys:
            return False
        expires = data.get("expires")
        if expires:
            try:
                if datetime.now() > datetime.fromisoformat(str(expires)):
                    return False
            except ValueError:
                return False
        if key == LEGACY_MASTER_KEY:
            return True
        return key in self._cache.cached()

    def is_usable(self) -> bool:
        """Можно ли работать: активная лицензия или живой пробный период."""
        return self.activated() or self.trial().active

    def state(self) -> dict:
        data = self.stored() or {}
        trial = self.trial()
        plan = None
        expires = None
        token = str(data.get("token") or "").strip()
        if token:
            try:
                info = verify_token(token, self.settings.license_public_keys, machine_hash=self.binding())
                plan = info.plan_name
                expires = info.expires_at.date().isoformat()
            except LicenseError:
                plan = None
        elif data.get("key"):
            key = str(data["key"]).upper()
            plan = "мастер (пример)" if key == LEGACY_MASTER_KEY else "старая схема"
            expires = str(data.get("expires") or "")[:10] or None
        return {
            "activated": self.activated(),
            "plan": plan,
            "expires": expires,
            "trial_active": trial.active,
            "trial_days_left": trial.days_left,
            "machine_code": self.machine_code(),
        }

    # ---------- активация ----------

    def activate(self, raw_token: str) -> dict:
        token = (raw_token or "").strip()
        if not token:
            raise LicenseError("Введите ключ")
        compact = token.replace(" ", "")
        if NEW_TOKEN_RE.match(compact):
            info = verify_token(
                compact, self.settings.license_public_keys, machine_hash=self.binding()
            )
            save_license_file(self.settings.license_file, compact, info)
            log.info("Лицензия активирована ключом Ed25519: %s до %s", info.plan_name, info.expires_at.date())
            return {"plan": info.plan_name, "expires": info.expires_at.date().isoformat()}

        if not self.settings.allow_legacy_keys:
            raise LicenseError("Неверный ключ")

        key = compact.upper()
        if key == LEGACY_MASTER_KEY:
            days = 99999
        else:
            keys = self._cache.refresh()
            if key not in keys:
                raise LicenseError("Неверный ключ")
            days = legacy_days(key)
        expires = datetime.now() + timedelta(days=days)
        self.settings.license_file.write_text(
            json.dumps({"key": key, "expires": expires.isoformat(timespec="seconds")},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        log.info("Лицензия активирована старым ключом, срок до %s", expires.date())
        return {"plan": "старая схема", "expires": expires.date().isoformat()}

    def reset(self) -> None:
        clear_license_file(self.settings.license_file)
        log.info("Файл лицензии удалён")
