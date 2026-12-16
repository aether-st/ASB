"""Лицензирование: офлайн-ключи с подписью Ed25519.

Ключевые решения (по итогам аудита):
* проверка лицензии не ходит в сеть ни на одном шаге: публичный ключ задаётся
  в ``.env`` рядом с приложением, подпись проверяется локально;
* привязка к компьютеру считается по КОРОТКОМУ КОДУ, который видит пользователь,
  поэтому ключ можно выпустить, не зная внутреннего отпечатка машины;
* поддержка прежней схемы ключей (мастер-пример и публичный список ключей)
  удалена полностью: старые ключи больше не активируют приложение, файл
  лицензии прежнего формата требует повторной активации новым ключом.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ..licensing.machine import binding_for_code, machine_code
from ..licensing.store import TrialStore, clear_license_file, load_license_file, save_license_file
from ..licensing.tokens import LicenseError, verify_token

log = logging.getLogger("asb.license")

TRIAL_CACHE_SECONDS = 60
NEW_TOKEN_RE = re.compile(r"^ASB1", re.IGNORECASE)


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


@dataclass
class TrialStatus:
    start: datetime | None
    days_left: int
    active: bool


class LicenseService:
    """Состояние лицензии/триала и активация офлайн-ключом."""

    def __init__(self, settings) -> None:
        self.settings = settings
        migrate_legacy_trial_files(settings.trial_paths())
        self._trial = TrialStore(settings.trial_paths(), trial_days=settings.trial_days)
        self._trial_cached: TrialStatus | None = None
        self._trial_checked_at: datetime | None = None
        self._old_format_warned = False

    # ---------- отпечаток машины ----------

    def machine_code(self) -> str:
        return machine_code()

    def binding(self) -> bytes:
        return binding_for_code(self.machine_code())

    # ---------- состояние ----------

    def stored(self) -> dict | None:
        """Содержимое license.key — только новый формат (подписанный токен ASB1-…)."""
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
        if not raw.get("token"):
            if not self._old_format_warned:
                self._old_format_warned = True
                log.warning(
                    "Файл лицензии %s записан прежней схемой ключей — она больше не поддерживается,"
                    " нужна повторная активация ключом ASB1-…",
                    path,
                )
            return None
        return load_license_file(path) or raw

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
        if not token:
            return False
        try:
            license_info = verify_token(
                token, self.settings.license_public_keys, machine_hash=self.binding()
            )
        except LicenseError as exc:
            log.info("Ключ в license.key недействителен: %s", exc)
            return False
        return not license_info.is_expired()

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
        if not NEW_TOKEN_RE.match(compact):
            raise LicenseError("Неверный ключ")
        info = verify_token(compact, self.settings.license_public_keys, machine_hash=self.binding())
        save_license_file(self.settings.license_file, compact, info)
        log.info("Лицензия активирована ключом Ed25519: %s до %s", info.plan_name, info.expires_at.date())
        return {"plan": info.plan_name, "expires": info.expires_at.date().isoformat()}

    def reset(self) -> None:
        clear_license_file(self.settings.license_file)
        log.info("Файл лицензии удалён")
