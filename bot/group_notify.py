"""Release v1.0 (BUG-11, BUG-16, BUG-107): the announcements to group chats go through a queue.

1.4.1 sent the opening, the reminder, «Приём закрыт» and the results to every chat inside the pass
of the Announcer: one chat after another, inside the update loop (with getChatMember for the count
of the reminder), and a chat whose send failed once (a network error) never got that announcement.

Now the Announcer writes one row per active chat into ``group_outbox`` in the same transaction as
the claim of the event (``Database.claim_event``), and this sender delivers them in its own task,
out of the update loop:

* No answer from Telegram (a network error, a timeout, a server error): the chat gets the message
  after 1 and 2 minutes, at most ``ATTEMPTS`` sends in all. Each attempt is counted in SQLite before
  the send, so a stop of the bot never repeats a send without end. In a chat a missing announcement
  is worse than a repeated one (the players have no other way to learn about the deadline or the
  results), so unlike a private notification (BUG-07) a send whose outcome is unknown is tried
  again too: rarely, the chat may see it twice.
* A flood limit (429): every chat waits as long as Telegram asks; that send is not an attempt.
* A group that became a supergroup: the message goes to the new chat, whether the move shows during
  the send (``service.safe_send``) or was seen before (``Database.migrated_to``, the record of the move
  kept since BUG-78). A row keeps the chat it was queued for; a supergroup that has a row of its own
  for the event gets the message once.
* The bot removed from the chat, the chat gone, or the message refused: the row is dropped.
* Right before each send the event is checked again with the rules of the private notifications
  (``private_notify.still_true``): the same Major; the opening and the reminder only while the stage
  is open and the owner keeps them on; «Приём закрыт» and the results only while they are news.
* An opening that stood for the reminder (it was announced inside the reminder window) and never
  reached a chat leaves the reminder for that chat (``fallback``, BUG-107).
* A long message of the classic mode goes in parts; a part that reached the chat is not sent again.

Without the task (tests, tools that run one pass) the Announcer delivers the rows itself right
after its pass (``flush``), as 1.4.1 did.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from .context import AppContext

log = logging.getLogger(__name__)

ATTEMPTS = 3          # sends of one row at most
LEASE = 120           # a row taken for a send is due again this long after, if the bot stopped meanwhile
BATCH = 50            # rows read from the queue at a time
# 1.5.1 (FA-24, Xel's #146): the end of Telegram's flood pause, kept in ``settings`` so that a restart
# inside the pause does not write to the other chats at once (before, it lived in memory only).
PAUSE_KEY = "group:flood_until"
PAUSE_MAX = 3600      # a stored pause longer than this (a wrong clock) is not believed


def _key(row: dict[str, Any]) -> tuple[str, str, str, int]:
    return row["major"], row["stage"], row["kind"], int(row["chat_id"])


class GroupNotifier:
    def __init__(self, ctx: "AppContext", announcer: Any):
        self.ctx = ctx
        self.announcer = announcer
        self.event = asyncio.Event()
        self.running = False
        self.pause_until = 0.0
        self.metrics = dict(sent=0, skipped=0, retried=0, dropped=0, paused=0)
        self.interval = 0.1         # between two messages to chats, as 1.4.1 paced them
        self._draining = asyncio.Lock()

    def wake(self) -> None:
        self.event.set()

    async def flush(self, snap: Any = None) -> None:
        """After a pass of the Announcer: wakes the sender's task; without it (tests, one-off tools)
        delivers what is due now with the snapshot the pass looked at, unless a delivery is at work
        already (it takes the new rows)."""
        if self.running:
            self.wake()
            return
        if self._draining.locked():
            return
        try:
            await self.drain(snap)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Объявления в беседы: ошибка рассылки")

    async def run(self) -> None:
        self.running = True
        try:
            while True:
                self.event.clear()
                try:
                    await self.drain()
                    delay = await self._delay()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Объявления в беседы: ошибка рассылки, повтор через минуту")
                    delay = 60.0
                if delay > 0:
                    try:
                        await asyncio.wait_for(self.event.wait(), delay)
                    except asyncio.TimeoutError:
                        pass
        finally:
            self.running = False

    async def _restore_pause(self) -> None:
        """1.5.1 (FA-24): the flood pause a previous run of the bot stored."""
        try:
            until = float(await self.ctx.db.get_setting(PAUSE_KEY) or 0)
        except (TypeError, ValueError):
            return
        if until == until and until > self.pause_until:          # not NaN
            self.pause_until = min(until, time.time() + PAUSE_MAX)

    async def _delay(self) -> float:
        now = time.time()
        if self.pause_until > now:
            return self.pause_until - now
        due = await self.ctx.db.next_group_at()
        return 3600.0 if due is None else min(3600.0, max(0.0, due - now))

    async def drain(self, snap: Any = None) -> int:
        """Delivers every row that is due now, one at a time; returns how many chats got theirs.
        ``snap``: the snapshot to check and write by; the bot's current one when not given."""
        async with self._draining:
            sent = 0
            seen: set[tuple[str, str, str, int]] = set()
            await self._restore_pause()
            while time.time() >= self.pause_until:
                rows = [r for r in await self.ctx.db.due_groups(int(time.time()), BATCH) if _key(r) not in seen]
                if not rows:
                    break
                for row in rows:
                    if time.time() < self.pause_until:
                        break
                    seen.add(_key(row))
                    if await self.deliver(row, snap) == "sent":
                        sent += 1
                        await asyncio.sleep(self.interval)   # after the row is written off, not before
            return sent

    async def deliver(self, row: dict[str, Any], snap: Any = None) -> str:
        from .private_notify import still_true
        ctx, db = self.ctx, self.ctx.db
        snap = ctx.snapshot if snap is None else snap
        if row["attempts"] >= ATTEMPTS:
            # Taken for its last send and never back: the bot stopped during that send.
            await self._drop(row)
            self.metrics["dropped"] += 1
            log.warning("Объявление в беседу: последняя из %d попыток прервана остановкой бота; больше не отправляется",
                        ATTEMPTS)
            return "dropped"
        now = time.time()
        if not still_true(ctx, row["major"], row["stage"], row["kind"], row["created_at"], now, snap):
            await db.done_group(row)
            self.metrics["skipped"] += 1
            return "skipped"
        chat_id = int(row["chat_id"])
        chat = await db.get_chat(chat_id)
        if not chat:
            # The group became a supergroup after the row was queued: the message goes there, unless
            # the supergroup has its own row of the event (it was an active chat at the claim too).
            moved = await db.migrated_to(chat_id)
            if moved is not None and not await db.has_group({**row, "chat_id": moved}):
                chat_id, chat = moved, await db.get_chat(moved)
        if not chat or not chat.get("active"):
            await db.done_group(row)
            self.metrics["skipped"] += 1
            return "skipped"
        if not await db.take_group(row, int(now) + LEASE):
            return "busy"                               # changed meanwhile: looked at again later
        taken = {**row, "attempts": row["attempts"] + 1}
        status, part, pause = await self.announcer.deliver_to(snap, row["stage"], row["kind"], chat_id,
                                                              skip=int(row["part"] or 0))
        if status in ("sent", "skipped"):
            await db.done_group(taken)
            if status == "sent" and (moved := await db.migrated_to(chat_id)) is not None:
                await db.done_group({**row, "chat_id": moved})   # the move showed in this send: it got it
            if status == "sent":
                # 1.5.1 (FA-08, Xel's #145 and A03): the groups that became this chat got it with this
                # send; their rows go. Before, a row of the old group still due after the supergroup's
                # own row was sent went to the supergroup again: two equal announcements.
                for old in await db.migrated_from(chat_id):
                    await db.done_group({**row, "chat_id": old})
            self.metrics[status] += 1
            return status
        if status == "flood":
            # Telegram's flood limit is for the whole bot: every chat waits; not an attempt.
            self.pause_until = time.time() + max(1.0, pause)
            try:
                await db.set_setting(PAUSE_KEY, repr(self.pause_until))          # 1.5.1 (FA-24)
            except Exception as exc:
                log.warning("Объявления в беседы: пауза Telegram не записана (%s)", type(exc).__name__)
            await db.release_group(row, int(self.pause_until) + 1, part)
            self.metrics["paused"] += 1
            return "pause"
        if status in ("gone", "rejected"):
            await db.done_group(taken)
            self.metrics["dropped"] += 1
            log.warning("Объявление в беседу не принято Telegram (%s)", "бот не может писать в беседу"
                        if status == "gone" else "сообщение отклонено")
            return "dropped"
        # No answer from Telegram: tried again after 1, 2 … minutes, at most ATTEMPTS sends in all.
        if taken["attempts"] >= ATTEMPTS:
            await self._drop(taken)
            self.metrics["dropped"] += 1
            log.warning("Объявление в беседу не доставлено после %d попыток", ATTEMPTS)
            return "dropped"
        await db.retry_group(taken, int(time.time()) + 60 * 2 ** (taken["attempts"] - 1), part)
        self.metrics["retried"] += 1
        return "retry"

    async def _drop(self, row: dict[str, Any]) -> None:
        """The row will not be sent. BUG-107: an opening that stood for the reminder and never reached
        the chat leaves the reminder for that chat; it is checked like any other row before it goes.
        1.5.1 (FA-16, Xel's A15): the row goes and the reminder comes in one transaction
        (Database.replace_group); when that fails, the row stays and is looked at again later."""
        try:
            await self.ctx.db.replace_group(row, row.get("fallback"), int(time.time()))
        except Exception as exc:
            log.warning("Объявление в беседу: строка не заменена (%s), повтор позже", type(exc).__name__)
