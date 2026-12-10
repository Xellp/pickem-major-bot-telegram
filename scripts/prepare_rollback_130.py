"""Prepare a v1.3.1 database for a rollback to v1.3.0 (owner-run, offline).

v1.3.1 keeps late picks (saved after the official deadline via manual OPEN) in
the ordinary ``picks`` row and preserves the competitive on-time version in
``pick_late.ontime_data``. v1.3.0 does not know ``pick_late`` and would count
the late version. This script puts the on-time versions back into ``picks``
(late-only forecasts are removed), then empties ``pick_late``.

Usage (bot STOPPED, single replica scaled to 0):
    python scripts/prepare_rollback_130.py /app/data/bot-import.db            # dry run
    python scripts/prepare_rollback_130.py /app/data/bot-import.db --apply    # backup + apply

A consistent backup copy (mode 0600) is written next to the database before any
change. Keep ``<db>.steam.key`` with every copy: without it the bot refuses to
open the database (Steam data is encrypted with that key).
Prints only counts; never prints user IDs or pick contents.

1.4.1: ``--apply`` takes the bot's own lock (``<db>.lock``, as ``bot.maintenance``
does) and refuses while the bot or a utility works with the database; the dry
run only counts and may run at any time.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("-"):
        print(__doc__); return 2
    path = Path(argv[0]); apply = "--apply" in argv[1:]
    if not path.is_file():
        print("Файл базы не найден"); return 2
    lock = None
    if apply:
        # 1.4.1 DB-01: a working bot keeps saving late forecasts into pick_late and holds the
        # forecasts in memory: preparing under it would rewrite forecasts behind its back.
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from bot.storage import ProcessLock, StorageError
        try:
            lock = ProcessLock(path.resolve())
        except StorageError as exc:
            print(f"{exc}. Подготовка не выполнена."); return 2
    try:
        return _run(path, apply)
    finally:
        if lock:
            lock.close()


def _run(path: Path, apply: bool) -> int:
    c = sqlite3.connect(str(path), timeout=10)
    try:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pick_late'").fetchone():
            print("Таблицы pick_late нет: подготовка не нужна."); return 0
        restore = c.execute("SELECT COUNT(*) FROM pick_late WHERE ontime_data IS NOT NULL").fetchone()[0]
        drop = c.execute("SELECT COUNT(*) FROM pick_late WHERE ontime_data IS NULL").fetchone()[0]
        print(f"Вернуть версию до дедлайна: {restore}; удалить только-поздние прогнозы: {drop}")
        if not apply:
            print("Пробный запуск. Для применения добавьте --apply."); return 0
        target = path.with_name(f"{path.name}.pre-rollback-{int(time.time())}.db")
        os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))  # private like bot backups
        dst = sqlite3.connect(str(target))
        with dst: c.backup(dst)
        dst.close()
        print(f"Резервная копия: {target.name}")
        with c:
            c.execute("""UPDATE picks SET data=(SELECT l.ontime_data FROM pick_late l WHERE l.major=picks.major
                         AND l.stage=picks.stage AND l.user_id=picks.user_id)
                         WHERE EXISTS(SELECT 1 FROM pick_late l WHERE l.major=picks.major AND l.stage=picks.stage
                         AND l.user_id=picks.user_id AND l.ontime_data IS NOT NULL)""")
            c.execute("""DELETE FROM picks WHERE EXISTS(SELECT 1 FROM pick_late l WHERE l.major=picks.major
                         AND l.stage=picks.stage AND l.user_id=picks.user_id AND l.ontime_data IS NULL)""")
            c.execute("DELETE FROM pick_late")
            # v1.3.0 treats manual_open as unknown (auto); make it explicit.
            c.execute("DELETE FROM settings WHERE key LIKE 'lock:%' AND value='manual_open'")
        ok = c.execute("PRAGMA integrity_check").fetchone()[0]
        print(f"Готово. integrity_check: {ok}")
        return 0 if ok == "ok" else 1
    finally:
        c.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
