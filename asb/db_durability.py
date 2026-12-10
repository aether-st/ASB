"""Надёжность SQLite: WAL, транзакции, проверка целостности, безопасный бэкап.

Как в 1С, но на SQLite:

* WAL + ``synchronous=FULL`` — при падении процесса (и даже при пропаже питания)
  подтверждённая транзакция не теряется;
* ``foreign_keys=ON`` и ``busy_timeout`` — ссылочная целостность и отсутствие
  «database is locked» при параллельном бэкапе;
* ``PRAGMA quick_check`` при старте: повреждённая база откладывается в сторону,
  а рабочая поднимается из последнего бэкапа;
* копия базы делается встроенным online-backup API SQLite (безопасно при WAL и
  параллельной записи), а не копированием файла.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from sqlalchemy import event

log = logging.getLogger("asb.db")

DEFAULT_BUSY_TIMEOUT_MS = 5000


def configure_sqlite(engine, *, synchronous: str = "FULL", busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> None:
    """Включить WAL и безопасные настройки на каждом новом соединении."""

    @event.listens_for(engine, "connect")
    def _apply_pragmas(dbapi_connection, _record):  # pragma: no cover - вызывается драйвером
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute(f"PRAGMA synchronous={synchronous}")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
            cursor.execute("PRAGMA temp_store=MEMORY")
        finally:
            cursor.close()


def journal_mode(db_path: Path) -> str:
    """Текущий режим журнала базы (для диагностики и тестов)."""
    if not db_path.exists():
        return "missing"
    with sqlite3.connect(db_path) as connection:
        return str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()


def quick_check(db_path: Path) -> tuple[bool, str]:
    """Быстрая проверка целостности. Возвращает (всё_хорошо, описание_проблем)."""
    if not db_path.exists():
        return True, "база ещё не создана"
    try:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as exc:  # pragma: no cover - экзотика ФС
        return False, f"не удалось открыть базу: {exc}"
    try:
        rows = connection.execute("PRAGMA quick_check").fetchall()
    except sqlite3.DatabaseError as exc:
        return False, f"база не читается: {exc}"
    finally:
        connection.close()
    problems = [str(row[0]) for row in rows if str(row[0]).lower() != "ok"]
    return (not problems), "; ".join(problems[:5])


def _set_aside(db_path: Path) -> Path:
    """Отложить повреждённую базу (вместе с -wal/-shm), вернуть новый путь."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    broken = db_path.with_name(f"{db_path.stem}.corrupt-{stamp}{db_path.suffix}")
    shutil.move(str(db_path), str(broken))
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    log.error("Повреждённая база отложена в %s", broken)
    return broken


def latest_backup(settings) -> Path | None:
    files = sorted(settings.backups_dir.glob("asb_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def ensure_integrity(settings) -> str:
    """Проверить базу при старте. Возвращает 'ok' | 'created' | 'restored' | 'failed'."""
    ok, problem = quick_check(settings.db_path)
    if ok:
        return "created" if not settings.db_path.exists() else "ok"

    log.critical("База не прошла проверку целостности: %s", problem)
    _set_aside(settings.db_path)
    backup = latest_backup(settings)
    if backup is None:
        log.critical("Бэкапов нет — база будет создана заново, старые данные в .corrupt-файле")
        return "failed"
    settings.instance_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(backup, settings.db_path)
    restored_ok, restored_problem = quick_check(settings.db_path)
    if not restored_ok:
        log.critical("Бэкап %s тоже повреждён: %s", backup.name, restored_problem)
        return "failed"
    log.warning("База восстановлена из бэкапа %s", backup.name)
    return "restored"


def wal_checkpoint(db_path: Path) -> None:
    """Слить WAL в основной файл (вызывается перед копированием/выключением)."""
    if not db_path.exists():
        return
    try:
        with sqlite3.connect(db_path) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as exc:  # pragma: no cover
        log.warning("Не удалось выполнить wal_checkpoint: %s", exc)


def online_backup(db_path: Path, target_path: Path) -> None:
    """Копия базы через встроенный backup API: безопасна при WAL и активной записи."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    destination = sqlite3.connect(target_path)
    try:
        with destination:
            source.backup(destination)
    finally:
        destination.close()
        source.close()
