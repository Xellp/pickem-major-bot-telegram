"""1.5.1 (FA-27): free space on the disk of the database.

Before, the bot looked at the free space only before a backup («Недостаточно свободного места для
резервной копии» in the log). When the disk filled up, every save of a forecast failed with the
general «Внутренняя ошибка сервера», and the owner learnt of it from the players. Now:

- every hour, with the backup round, the bot measures the free space of the folder of the database.
  Below ``LOW_MIN`` (or below twice the size of the database with its WAL: a backup needs the size of
  the database once more) it writes a warning to the log and sends one message to the admins; again
  after 24 hours while the space stays low, and again when it ran low a second time;
- a write that failed for lack of space (the Mini App answers 503, bot/webapp.py) tells the admins at
  once, at most once an hour;
- /status and «Админ-панель › Система» show the free space (Database.storage_status).
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

LOW_MIN = 200 * 1024 * 1024        # bytes free below which the space is low, whatever the database size
REMIND = 24 * 3600                 # the admins are told again after this while the space stays low
FULL_REMIND = 3600                 # a failed write for lack of space: at most one message an hour


def low_limit(size: int) -> int:
    """The free space below which the disk counts as low for a database (+ WAL) of ``size`` bytes."""
    return max(LOW_MIN, 2 * max(0, int(size)))


def megabytes(n: int | None) -> str:
    if n is None:
        return "—"
    mb = max(0, n) / (1024 * 1024)
    return f"{mb:.1f} МБ" if mb < 10 else f"{mb:.0f} МБ"


def measure(path: str | Path) -> tuple[int | None, int]:
    """(free bytes on the disk of the database or None, size of the database with its WAL)."""
    db = Path(path)
    size = 0
    for p in (db, Path(str(db) + "-wal")):
        try:
            size += p.stat().st_size
        except OSError:
            pass
    try:
        free = shutil.disk_usage(db.resolve().parent).free
    except OSError:
        free = None
    return free, size


def low_text(free: int | None, size: int) -> str:
    return (f"⚠️ Мало места на диске бота: свободно {megabytes(free)}, база {megabytes(size)}.\n"
            "Когда место закончится, игроки не смогут сохранять прогнозы, а резервные копии перестанут "
            "создаваться. Освободите место на диске с папкой базы (DB_PATH) или увеличьте диск.")


def full_text(free: int | None) -> str:
    return (f"⚠️ На диске бота закончилось место (свободно {megabytes(free)}): изменения игроков не "
            "сохраняются, Mini App отвечает «Сервер временно не может сохранять данные».\n"
            "Освободите место на диске с папкой базы (DB_PATH). Перезапуск не нужен: как только место "
            "появится, бот снова сохраняет.")


class DiskWatch:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.free: int | None = None
        self.size = 0
        self.low = False
        self.checked_at = 0.0
        self.told_low = 0.0
        self.told_full = 0.0
        self._task: asyncio.Task | None = None

    async def check(self) -> bool:
        """One measurement (the backup round, hourly). True when the space is low."""
        free, size = await asyncio.to_thread(measure, self.ctx.db.path)
        self.free, self.size, self.checked_at = free, size, time.time()
        if free is None:
            return False
        was, self.low = self.low, free < low_limit(size)
        if not self.low:
            if was:
                log.info("Место на диске базы есть снова: свободно %s", megabytes(free))
            self.told_low = 0.0
            return False
        log.warning("Мало места на диске базы: свободно %s, база %s", megabytes(free), megabytes(size))
        if time.time() - self.told_low >= REMIND and await self.tell(low_text(free, size)):
            self.told_low = time.time()
        return True

    def full_now(self) -> None:
        """A write failed for lack of space: tell the admins now, in the background, at most once an
        hour. Called from the request that failed; never waits for Telegram."""
        now = time.time()
        if now - self.told_full < FULL_REMIND or (self._task is not None and not self._task.done()):
            return
        self.told_full = now
        try:
            self._task = asyncio.get_running_loop().create_task(self._full())
        except RuntimeError:
            self._task = None

    async def _full(self) -> None:
        try:
            free, size = await asyncio.to_thread(measure, self.ctx.db.path)
            self.free, self.size, self.checked_at, self.low = free, size, time.time(), True
            await self.tell(full_text(free))
        except Exception as exc:          # never an unhandled error in a background task
            log.warning("Сообщение админам о месте на диске не отправлено (%s)", type(exc).__name__)

    async def tell(self, text: str) -> bool:
        bot = getattr(self.ctx, "bot", None)
        admins = sorted(getattr(getattr(self.ctx, "settings", None), "admin_ids", ()) or ())
        told = 0
        for admin_id in admins:
            try:
                await bot.send_message(admin_id, text)
                told += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                pass                     # the admin has not written to the bot yet, or Telegram is down
        return told > 0


def service(ctx: Any) -> DiskWatch:
    found = getattr(ctx, "disk", None)
    if found is None:
        found = ctx.disk = DiskWatch(ctx)
    return found
