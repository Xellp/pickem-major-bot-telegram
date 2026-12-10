"""Release v1.0 (BUG-24, BUG-54, N4): supervision of the bot's background tasks.

Every background task of the bot (data updates, code updates, the Major auto-switch, backups, the
@BotFather settings, picture cards, the Steam queue, private notifications, team emoji, the tunnel)
runs under a Supervisor. A task that ends with an error is logged with its name, the error type and
the place (file:line of the innermost frame of the bot's own code; the log never prints tracebacks)
and is started again after a pause: 5 s, doubled after every failure up to 15 minutes, and 5 s again
once a task has worked for 10 minutes. Before, such a task ended silently and the bot went on without
it until the next restart (the data stopped updating, the Steam queue stopped, notifications stopped).

A task may report a pulse (beat). A task given a period that stays silent for longer than it is
shown as stalled and logged once; it is not cancelled (it may be in the middle of a backup).
A task that returns by itself is done and is not started again.

The state goes to /healthz («tasks») and to the admin «Система» (status()).
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

log = logging.getLogger(__name__)

FIRST_PAUSE = 5.0
MAX_PAUSE = 900.0
HEALTHY_AFTER = 600.0       # a task that worked this long starts again after FIRST_PAUSE
WATCH_EVERY = 60.0
_ROOT = Path(__file__).resolve().parent


def place_of(exc: BaseException) -> str:
    """The innermost frame of the bot's own code in the traceback of ``exc``: «bot/x.py:12 (func)»."""
    found = ""
    tb = exc.__traceback__
    while tb is not None:
        path = Path(tb.tb_frame.f_code.co_filename)
        try:
            rel = path.resolve().relative_to(_ROOT.parent)
        except (ValueError, OSError):
            rel = None
        if rel is not None and rel.parts and rel.parts[0] == _ROOT.name:
            found = f"{rel.as_posix()}:{tb.tb_lineno} ({tb.tb_frame.f_code.co_name})"
        tb = tb.tb_next
    return found


@dataclass
class _Entry:
    name: str
    factory: Callable[[], Awaitable[Any]]
    period: float | None
    task: asyncio.Task | None = None
    state: str = "running"          # running, waiting (paused before a restart), done, stopped
    restarts: int = 0
    error: str = ""                 # type of the last error
    place: str = ""
    failed_at: int = 0              # wall-clock time of the last failure
    started: float = 0.0            # monotonic time of the current start
    beat_at: float | None = None
    stalled: bool = False
    trouble: str = ""               # report(): the task works, but what it keeps up is down (cloudflared)


class Supervisor:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep):
        self._clock = clock
        self._sleep = sleep
        self._entries: dict[str, _Entry] = {}
        self._watch: asyncio.Task | None = None

    # ----------------------------------------------------------------- tasks
    def start(self, name: str, factory: Callable[[], Awaitable[Any]], *, period: float | None = None) -> asyncio.Task:
        """Runs ``factory()`` under supervision as task ``name``. ``period``: the longest silence
        between two beat(name) calls before the task counts as stalled (None: never)."""
        entry = self._entries[name] = _Entry(name, factory, period)
        entry.task = asyncio.create_task(self._run(entry), name=f"supervised:{name}")
        if self._watch is None or self._watch.done():
            self._watch = asyncio.create_task(self._watcher(), name="supervisor:watch")
        return entry.task

    def beat(self, name: str) -> None:
        """The task ``name`` is alive and working (its loop went round)."""
        entry = self._entries.get(name)
        if entry is not None:
            entry.beat_at = self._clock()
            if entry.stalled:
                entry.stalled = False
                log.info("Фоновая задача %s снова подаёт пульс", name)

    def report(self, name: str, error: str | None) -> None:
        """Trouble of what the task keeps up, without the task ending: with ``error`` the task shows
        as failing and its restarts grow (cloudflared exited and waits for a new start); None: it
        works again."""
        entry = self._entries.get(name)
        if entry is None:
            return
        if error:
            entry.trouble = entry.error = str(error)[:60]
            entry.place, entry.failed_at = "", int(time.time())
            entry.restarts += 1
        else:
            entry.trouble = ""

    async def _run(self, entry: _Entry) -> None:
        pause = FIRST_PAUSE
        while True:
            entry.state = "running"
            entry.started = self._clock()
            entry.beat_at, entry.trouble = None, ""
            try:
                await entry.factory()
            except asyncio.CancelledError:
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    entry.state = "stopped"
                    raise
                error, place = "CancelledError", ""          # cancelled from inside, not by the bot's stop
            except Exception as exc:
                error, place = type(exc).__name__, place_of(exc)
            else:
                entry.state = "done"
                log.info("Фоновая задача %s завершилась", entry.name)
                return
            if self._clock() - entry.started >= HEALTHY_AFTER:
                pause = FIRST_PAUSE
            entry.restarts += 1
            entry.error, entry.place, entry.failed_at = error, place, int(time.time())
            entry.state = "waiting"
            entry.stalled = False
            log.error("Фоновая задача %s упала: %s%s; перезапуск через %d с (перезапусков: %d)",
                      entry.name, error, f" в {place}" if place else "", pause, entry.restarts)
            await self._sleep(pause)
            pause = min(pause * 2, MAX_PAUSE)

    async def _watcher(self) -> None:
        while True:
            await asyncio.sleep(WATCH_EVERY)
            self.check()

    def check(self) -> None:
        """Marks (and logs once) the tasks that stopped giving their pulse."""
        now = self._clock()
        for entry in self._entries.values():
            if entry.state != "running" or not entry.period:
                continue
            silent = now - (entry.beat_at if entry.beat_at is not None else entry.started)
            if silent > entry.period and not entry.stalled:
                entry.stalled = True
                log.warning("Фоновая задача %s не подаёт пульс %d мин", entry.name, silent // 60)

    async def stop(self) -> None:
        tasks = [e.task for e in self._entries.values() if e.task is not None]
        if self._watch is not None:
            tasks.append(self._watch)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # ----------------------------------------------------------------- state
    def status(self) -> list[dict[str, Any]]:
        """For the admin «Система»: one row per task, no secrets (names, states, error types)."""
        self.check()
        rows = []
        for e in self._entries.values():
            state = "waiting" if e.trouble and e.state == "running" else "stalled" if e.stalled else e.state
            rows.append({"name": e.name, "state": state, "restarts": e.restarts, "error": e.error or None,
                         "place": e.place or None, "failed_at": e.failed_at or None})
        return rows

    def health(self) -> dict[str, Any]:
        """For /healthz: whether every task works, the names of the failing and the stalled ones."""
        rows = self.status()
        failed = [r["name"] for r in rows if r["state"] == "waiting"]
        stalled = [r["name"] for r in rows if r["state"] == "stalled"]
        return {"ok": not failed and not stalled, "failed": failed, "stalled": stalled,
                "restarts": sum(r["restarts"] for r in rows)}
