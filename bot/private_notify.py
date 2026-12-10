"""Stage notifications in the private chat with the bot (1.4.0 fix 10).

Groups get the stage messages from the Announcer (bot/updater.py). A player who turns this on
(Mini App «Профиль › Уведомления» or /notify in the private chat) also gets them personally:

- ``open``   — приём прогнозов открыт (only while the owner keeps «Открытие прогнозов» on);
- ``remind`` — the deadline is near (REMIND_BEFORE_MINUTES / admin panel). 1.5.4 patch
  «Напоминание в личку» (Xel 2026-12-10: the groups got it, the private chat did not): to every
  subscribed player, as in the groups; the text says whether the player's forecast is saved (it
  can still be changed) or not made yet. Before, only players without a forecast got it;
- ``lock``   — приём закрыт, the player's forecast as it counts (sent without sound);
- ``finish`` — the player's result of the stage; after the playoffs also the champion and the
  player's result of the Major with the place in the global rating.

The Announcer only queues rows at the moment it claims the event (one SQL statement for all
subscribers, table ``notify_outbox``). 1.4.1 (NOT-01): the claim also records, in its own
transaction, that the private notifications of the event are due (``notify_events``); the rows
are queued and the record is closed in one transaction (``fan_out``). When that fails (an
SQLite error) or the bot stops between the two, the record stays open and ``recover`` queues the
notifications at the next data update: fix 11 claimed the event first and swallowed the error,
so they were lost. The group message never waits for the private queue. An event with no
subscriber is closed with zero rows; a record is written only when 1.4.1 claims an event, so
nothing claimed by an older build is sent afterwards. The sender below delivers them at a bounded rate
(PERF_NOTIFY_PER_SEC), checks at the moment of sending that the message is still true (the
stage is still open, the player is still subscribed …), keeps the queue across restarts,
waits when Telegram asks to (429), and turns the subscription off when Telegram answers that
the player stopped or blocked the bot.

1.4.1 (NOT-02, NOT-03), changed in Release v1.0 (BUG-07): how one queued notification is sent:
at most once, and at most ``ATTEMPTS`` tries when Telegram surely did not get it. Right before the
message goes to Telegram one write takes the row (``Database.take_notify``): it moves the row from
``notify_outbox`` to ``notify_sending`` with the attempt counted, and it succeeds only while the row
is still queued (turning the notifications off or a block drops it) and the player is still
subscribed (since the 1.5.4 patch a reminder no longer needs «no forecast»; its words about the
forecast are read when the message is prepared). Whatever changed while the message was
prepared (the global rating for a result can take seconds) is so checked again in that write, and
the stage, the owner's settings and the deadline once more right before the send (BUG-61, BUG-62);
only the network call itself remains. A message Telegram accepted is then deleted; when that write
fails, the bot keeps the row as delivered and tries the deletion again with a growing pause
(BUG-81), never sending it again. Telegram answered with an error, or no connection could be made:
the row goes back to the queue and is tried again (at most ``ATTEMPTS`` times). A send whose outcome
is unknown (a timeout or a connection broken after the request left, or a stop of the bot during the
send) is logged as such and NOT tried again: 1.4.1 tried it again, and a player could get the same
message twice; now such a message may rarely be lost instead. Telegram's Bot API cannot confirm a
delivery and an SQLite commit together: exactly-once is not claimed. A flood limit (429) is not an
attempt: the row goes back as it was.
"""
from __future__ import annotations

import asyncio
import html
import logging
import math
import time
from typing import TYPE_CHECKING, Any

from . import perf
from .compact import deadline, esc, short
from .major import FINISHED, LIVE
from .scoring import CORRECT, MARK, PENDING, evaluate
from .service import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from .team_icons import format_team, plain

try:
    from aiogram.exceptions import TelegramNetworkError
except ImportError:  # pragma: no cover - the bot always has aiogram; tests may run without it
    class TelegramNetworkError(TelegramAPIError):
        pass

if TYPE_CHECKING:  # pragma: no cover
    from .context import AppContext
    from .major import MajorSnapshot, StageData

log = logging.getLogger(__name__)

# Who gets each kind: everyone subscribed (None), only players without a forecast for the
# stage (False), only players with one (True). 1.5.4 patch «Напоминание в личку»: the reminder
# goes to everyone subscribed, as in the groups (it was False: only players without a forecast).
KINDS: dict[str, bool | None] = {"open": None, "remind": None, "lock": True, "finish": True}
SILENT = frozenset({"lock"})
# A lock or result message that waited this long (the bot was down) is no longer news.
MAX_AGE = {"lock": 6 * 3600, "finish": 24 * 3600}
ATTEMPTS = 3          # tries of one row at most when Telegram surely did not get it; then it is dropped
CONFIRM_PAUSE = 60    # Release v1.0 (BUG-81): first pause before the deletion of a delivered row is tried again
# 1.4.1: an event whose notifications could not be queued for this long is closed without them
# (the longest any kind stays news: MAX_AGE).
PENDING_AGE = 24 * 3600
BATCH = 50            # rows read from the queue at a time
# Release v1.0 (BUG-43): an import from the game at the close that failed and was not followed by a
# successful import of the same player and stage (the «late» import an hour after the close, or the
# player's own one). Any failed import used to count, so a failure that a later import repaired
# still put «Некоторые прогнозы Steam не удалось проверить» into the close and the results.
# Params: major, stage. Shared with Announcer._import_warning (bot/updater.py).
UNCHECKED_IMPORT = ("SELECT 1 FROM steam_jobs j WHERE j.major_key=? AND j.stage=? AND j.operation='pull' "
                    "AND j.automatic=1 AND j.status='failed' AND NOT EXISTS (SELECT 1 FROM steam_jobs k "
                    "WHERE k.major_key=j.major_key AND k.user_id=j.user_id AND k.stage=j.stage "
                    "AND k.operation='pull' AND k.id>j.id AND k.status='success')")
FOOTER = "<i>Выключить эти уведомления: /notify</i>"
SWISS_ROWS = (("3-0", "3–0"), ("adv", "Проход"), ("0-3", "0–3"))
PLAYOFF_ROWS = (("qf", "Четвертьфиналы"), ("sf", "Полуфиналы"), ("final", "Чемпион"))
UNREACHABLE = ("Бот не может написать вам в личку. Откройте чат с ботом, нажмите «Запустить» "
               "и включите уведомления снова.")


def event_since(stage: "StageData", kind: str, now: float) -> float:
    """Release v1.0 (BUG-04, BUG-17): the sport moment an event of a started stage belongs to, never
    later than ``now``. The close is as old as the deadline (the first match), the results are as
    old as the last match of the stage. 1.4.1 counted the age of the results, and with one source
    also of the close, from the moment the bot learnt of them: after a stop of a few days the bot
    announced a close or the results of days ago as news. Other events: ``now``."""
    moment = None
    if kind == "lock":
        moment = stage.lock_at or min((m.time for m in (*stage.matches, *stage.upcoming) if m.time), default=None)
    elif kind == "finish":
        moment = max((m.time for m in stage.matches if m.time), default=None)
    return min(now, moment) if moment else now


def too_old(stage: "StageData", kind: str, now: float, known: float | None = None) -> bool:
    """Whether a «lock» / «finish» is no longer news (``MAX_AGE`` from its sport moment, or from
    ``known`` when that is earlier)."""
    if kind not in MAX_AGE:
        return False
    since = event_since(stage, kind, now)
    if known is not None:
        since = min(since, known)
    return now - since > MAX_AGE[kind]


def still_true(ctx: "AppContext", major: str, sk: str, kind: str, created_at: float | None, now: float,
               snap: "MajorSnapshot | None" = None) -> bool:
    """Release v1.0 (BUG-61, BUG-62): what must hold at the moment a queued notification is sent,
    read from the bot's current snapshot (``snap``: the one a pass has just looked at) and settings:
    the same Major and stage; an opening only while the owner keeps «Открытие прогнозов» on and the
    stage is open; a reminder only while reminders are on, the stage is open and its deadline is
    ahead; a close or the results only while the stage is live or finished and the event is still
    news (``MAX_AGE`` from its sport moment). 1.4.1 checked the owner's settings only when the event
    was queued, and the stage only while the message was prepared, not right before it went. The
    group sender (bot/group_notify.py, BUG-11) checks its rows by the same rules."""
    snap = ctx.snapshot if snap is None else snap
    if snap.key != major or sk not in snap.stages or kind not in KINDS:
        return False
    stage = snap.stages[sk]
    if kind == "open":
        return bool(ctx.settings.notify_stage_open) and stage.is_open(now)
    if kind == "remind":
        return (bool(ctx.settings.remind_before) and stage.is_open(now) and bool(stage.lock_at)
                and stage.lock_at > now)
    if too_old(stage, kind, now, created_at):
        return False
    return stage.status == (LIVE if kind == "lock" else FINISHED)


def _not_sent(exc: BaseException) -> bool:
    """Release v1.0 (BUG-07): the request surely did not reach Telegram: no connection could be
    made (DNS, refused, proxy, TLS handshake). Anything else that breaks after the request left
    (a timeout, a reset or closed connection) leaves the outcome unknown."""
    original = getattr(exc, "original", None)
    try:
        from aiohttp import ClientConnectorError
    except ImportError:  # pragma: no cover - aiohttp comes with aiogram
        ClientConnectorError = None
    if ClientConnectorError is not None and isinstance(original, ClientConnectorError):
        return True
    message = str(getattr(exc, "message", "") or "")
    return message.startswith(("ClientConnectorError", "ClientConnectorDNSError", "ClientProxyConnectionError",
                               "ClientConnectorSSLError", "ClientConnectorCertificateError"))


# ------------------------------------------------------------------ texts
def _left(seconds: float) -> str:
    minutes = max(1, math.ceil(seconds / 60))
    if minutes < 60:
        return f"{minutes} мин"
    hours, rest = divmod(minutes, 60)
    return f"{hours} ч" + (f" {rest} мин" if rest else "")


def _until(stage: "StageData", tz) -> str:
    return "До " + deadline(stage.lock_at, tz) if stage.lock_at else "Дедлайн уточняется"


def _team(name: Any, icons: dict | None, mark: str | None = None) -> str:
    label = short(name, 40)
    text = format_team(label, {label: icons[name]}) if icons and name in icons else html.escape(label)
    return (MARK[mark] + " " + text) if mark else text


def pick_lines(stage: "StageData", picks: dict[str, Any], ev: dict[str, Any] | None,
               icons: dict | None = None) -> list[str]:
    """The player's forecast in the Mini App's words (3–0, Проход, 0–3; Четвертьфиналы,
    Полуфиналы, Чемпион); with ``ev`` every team gets ✅, ❌ or ⏳."""
    lines = []
    if stage.kind == "playoffs":
        for key, label in PLAYOFF_ROWS:
            teams = [picks.get("final")] if key == "final" else list(picks.get(key) or [])
            marks = ([ev["final"]] if key == "final" else list(ev[key])) if ev else []
            lines.append(f"<b>{label}:</b> " + ", ".join(
                _team(t, icons, marks[i] if i < len(marks) else None) for i, t in enumerate(teams) if t))
        return lines
    for key, label in SWISS_ROWS:
        teams = list(picks.get(key) or [])
        lines.append(f"<b>{label}:</b> " + ", ".join(
            _team(t, icons, (ev["items"].get(t, PENDING) if ev else None)) for t in teams))
    return lines


def _how(stage: "StageData", threshold: int) -> list[str]:
    if stage.kind == "playoffs":
        return ["Заполните сетку: победители 4 четвертьфиналов, 2 финалиста и чемпион.",
                "Три зачёта: не менее 2 верных из 4 четвертьфиналов, не менее 1 верного из 2 полуфиналов "
                "и верно предсказанный чемпион."]
    return ["Выберите 10 команд:", "2 пройдут 3–0", "6 пройдут с 3–1 или 3–2", "2 вылетят 0–3",
            f"Зачёт — от {threshold} верных из 10."]


def open_text(snap: "MajorSnapshot", stage: "StageData", tz, threshold: int, has_forecast: bool) -> str:
    body = (["✅ Ваш прогноз уже сохранён. Изменить его можно до дедлайна."] if has_forecast
            else _how(stage, threshold))
    return "\n".join([f"🎯 <b>{esc(stage.title, 52)} · приём прогнозов открыт</b>", esc(snap.name, 80),
                      _until(stage, tz), "", *body, "", FOOTER])


def remind_text(stage: "StageData", tz, now: float, has_forecast: bool = False) -> str:
    body = ("✅ Ваш прогноз сохранён. Изменить его можно до дедлайна." if has_forecast
            else "Вы ещё не сделали прогноз на эту стадию.")
    return "\n".join([f"⏰ <b>{esc(stage.title, 52)} · приём закроется через {_left(stage.lock_at - now)}</b>",
                      _until(stage, tz), "", body, "", FOOTER])


def lock_text(stage: "StageData", picks: dict[str, Any], icons: dict | None, steam_warning: bool) -> str:
    lines = [f"🔒 <b>{esc(stage.title, 52)} · прогнозы закрыты</b>", "Ваш прогноз зафиксирован:", "",
             *pick_lines(stage, picks, None, icons), ""]
    if steam_warning:
        lines += ["⚠️ Прогноз из игры проверить не удалось, здесь сохранённый в боте.", ""]
    lines += ["Итоги пришлю после последнего матча стадии.", "", FOOTER]
    return "\n".join(lines)


def _points(n: int) -> str:
    from .texts import plural
    return f"{n} {plural(n, ('очко', 'очка', 'очков'))}"


def _passes(n: int) -> str:
    from .texts import plural
    return f"{n} {plural(n, ('зачёт', 'зачёта', 'зачётов'))}"


def finish_text(snap: "MajorSnapshot", stage: "StageData", picks: dict[str, Any], threshold: int,
                icons: dict | None, standing: dict[str, int] | None, steam_warning: bool) -> str:
    ev = evaluate(stage, picks, threshold)
    unsure = bool(ev and (ev.get("pending") or ev.get("unresolved")))
    if stage.kind == "playoffs":
        champion = stage.po.get("final")
        lines = [f"🏆 <b>{esc(champion)} — чемпион {esc(snap.name, 80)}!</b>" if champion
                 else f"🏁 <b>{esc(stage.title, 52)} · итоги</b>", ""]
        lines.append(f"Ваш плей-офф: {_passes(ev['challenges_done'])} из 3" if not unsure
                     else "Итог плей-офф уточняется: часть результатов ещё не подтверждена.")
        score = ev["score"]
        lines.append(("✅" if ev["challenges"]["qf"] else "❌") + f" Четвертьфиналы: {score['qf']} из 4")
        lines.append(("✅" if ev["challenges"]["sf"] else "❌") + f" Полуфиналы: {score['sf']} из 2")
        lines.append(("✅" if ev["final"] == CORRECT else "❌") + " Чемпион: " + _team(picks.get("final"), icons))
    else:
        correct = ev["correct"]
        if unsure:
            head = f"Итог уточняется: пока верных {correct} из 10."
        elif ev["passed"]:
            head = f"Ваш результат: {correct} из 10 — зачёт ✅"
        else:
            head = f"Ваш результат: {correct} из 10 — без зачёта (нужно от {threshold})"
        lines = [f"🏁 <b>{esc(stage.title, 52)} · итоги</b>", head, "", *pick_lines(stage, picks, ev, icons)]
    if steam_warning:
        lines += ["", "⚠️ Прогноз из игры проверить не удалось, итог по сохранённому в боте."]
    if standing:
        lines.append("")
        if stage.kind == "playoffs":
            lines.append(f"Итог мажора: {_points(standing['points'])} · {_passes(standing['passes'])} "
                         f"из {standing['pass_total']}")
        lines.append(f"Место в общем рейтинге: {standing['place']} из {standing['total']}")
    lines += ["", FOOTER]
    return "\n".join(lines)


def what_text(ctx: "AppContext") -> str:
    """What the subscription brings, by the owner's current settings («Уведомления» in the admin panel)."""
    parts = []
    if ctx.settings.notify_stage_open:
        parts.append("открытие приёма прогнозов")
    if ctx.settings.remind_before:
        parts.append(f"напоминание за {_left(ctx.settings.remind_before)} до дедлайна")
    parts += ["ваш прогноз при закрытии приёма", "ваши итоги стадии"]
    return ", ".join(parts[:-1]) + " и " + parts[-1]


def status_text(ctx: "AppContext", on: bool, reason: str | None, has_forecast: bool | None = None) -> str:
    """The /notify answer and the confirmation after turning notifications on."""
    snap = ctx.snapshot
    if not on:
        lines = ["🔕 <b>Уведомления о стадиях выключены</b>"]
        if reason == "blocked":
            lines.append("Бот не смог написать вам: похоже, его останавливали или блокировали.")
        lines.append(f"Если включить, бот пришлёт сюда: {what_text(ctx)}.")
        return "\n".join(lines)
    lines = ["🔔 <b>Уведомления о стадиях включены</b>", f"Пришлю сюда: {what_text(ctx)}."]
    stage = snap.stages.get(snap.current_stage_key())
    if stage is not None and stage.is_open():
        lines += ["", f"Сейчас открыт приём на {esc(stage.title, 52)}. {_until(stage, ctx.tz)}."]
        if has_forecast is False:
            lines.append("Ваш прогноз на эту стадию ещё не сделан.")
    lines += ["", "Выключить: /notify или «Профиль» в Pick’em."]
    return "\n".join(lines)


# --------------------------------------------------------------- buttons
def app_button(ctx: "AppContext", label: str):
    url = ctx.webapp_link() if getattr(ctx, "webapp_url", None) else None
    if not url:
        return None
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label, web_app=WebAppInfo(url=url))]])


def toggle_markup(on: bool):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from .keyboards import NotifyCb
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="🔕 Выключить" if on else "🔔 Включить", callback_data=NotifyCb(act="off" if on else "on").pack())]])


# ----------------------------------------------------------- subscription
async def state(ctx: "AppContext", uid: int, user: dict[str, Any] | None = None,
                current: dict[str, Any] | None = None) -> dict[str, Any]:
    """The Profile switch: on/off, why it is off, what it sends (owner settings) and whether
    Telegram already lets the bot write to the player (``allows_write_to_pm`` of the signed
    sign-in data; without it the Mini App asks the player first). ``current``: the choice
    already read with the player's state (Database.player_state, 1.4.1); else it is read here."""
    if current is None:
        current = await ctx.db.get_notify(uid)
    return {"on": current["on"], "reason": current["reason"], "open": bool(ctx.settings.notify_stage_open),
            "remind_minutes": int(ctx.settings.remind_before // 60),
            "write_access": bool(user and user.get("allows_write_to_pm") is True)}


async def has_forecast(ctx: "AppContext", uid: int) -> bool | None:
    snap = ctx.snapshot
    key = snap.current_stage_key()
    if key not in snap.stages:
        return None
    return await ctx.db.get_picks(snap.key, key, uid) is not None


async def turn_on(ctx: "AppContext", uid: int, *, confirm: bool = True) -> tuple[bool, str | None, bool]:
    """Turns the player's notifications on and writes the confirmation to the private chat.
    Returns (ok, error, confirmed). When Telegram refuses (the player never started the bot,
    stopped or blocked it) the choice goes back to off with reason «blocked»: nothing could be
    delivered. Turning on what is already on sends nothing."""
    changed, generation = await ctx.db.switch_notify(uid, True)
    if not confirm or not changed:
        return True, None, False
    text = status_text(ctx, True, None, await has_forecast(ctx, uid))
    try:
        await ctx.bot.send_message(uid, text)
        return True, None, True
    except TelegramForbiddenError:
        if await _blocked(ctx, uid, generation):
            return False, UNREACHABLE, False
    except TelegramBadRequest as exc:
        if "chat not found" in str(exc).lower():
            if await _blocked(ctx, uid, generation):
                return False, UNREACHABLE, False
        else:
            log.warning("Подтверждение уведомлений не отправлено (%s)", type(exc).__name__)
    except (TelegramAPIError, asyncio.TimeoutError, OSError) as exc:
        # 429 or a network error: the choice is saved, the stage messages will try again.
        log.warning("Подтверждение уведомлений не отправлено (%s)", type(exc).__name__)
    return True, None, False


async def _blocked(ctx: "AppContext", uid: int, generation: int) -> bool:
    """Telegram answered that the bot cannot write to the player: the choice goes to off with
    reason «blocked». Release v1.0 (BUG-74): only while it is still the choice this answer is for. A
    late answer to an old confirmation (the player turned the notifications off and on again
    meanwhile, and the new confirmation went through) used to turn the new choice off."""
    return await ctx.db.set_notify(uid, False, "blocked", if_generation=generation)


async def turn_off(ctx: "AppContext", uid: int) -> None:
    await ctx.db.set_notify(uid, False, "user")


# ------------------------------------------------------------------ sender
def _key(row: dict[str, Any]) -> tuple[str, str, str, int]:
    return row["major"], row["stage"], row["kind"], int(row["user_id"])


class PrivateNotifier:
    def __init__(self, ctx: "AppContext"):
        self.ctx = ctx
        self.event = asyncio.Event()
        # 1.4.1 (NOT-02): uncertain = sends whose outcome is unknown; unconfirmed = accepted by
        # Telegram but not deleted from the queue at once (the database refused the write).
        self.metrics = dict(queued=0, sent=0, skipped=0, blocked=0, errors=0, uncertain=0, unconfirmed=0)
        self.pause_until = 0.0
        self.interval = 1.0 / max(1, perf.NOTIFY_PER_SEC)
        self._standings: dict[str, Any] | None = None
        # 1.4.1 (NOT-02): rows Telegram accepted whose deletion failed: never sent again. Release v1.0
        # (BUG-81): each with the pause before its deletion is tried again ({"row", "pause", "next"}).
        self._delivered: dict[tuple[str, str, str, int], dict[str, Any]] = {}

    # The Announcer calls this when it claims an event (once per Major, stage and kind).
    async def enqueue(self, snap: "MajorSnapshot", sk: str, kind: str) -> int:
        try:
            count = await self.ctx.db.enqueue_notify(snap.key, sk, kind, KINDS[kind])
        except Exception:
            log.exception("Уведомления в личку не поставлены в очередь")
            return 0
        if count:
            self.metrics["queued"] += count
            log.info("Уведомления в личку: %s %s — в очереди %d", sk, kind, count)
            self.event.set()
        return count

    async def fan_out(self, major: str, sk: str, kind: str, *, skip: bool = False) -> int | None:
        """1.4.1 (NOT-01): queues the private notifications of an event the Announcer claimed with
        ``Database.claim_event``. Returns how many were queued (0: no subscriber, or queued
        before); None when the queue could not be written: the event stays recorded as due and
        ``recover`` tries again, so an SQLite error is never taken for «nobody to notify»."""
        try:
            count = await self.ctx.db.queue_event(major, sk, kind, KINDS.get(kind), skip=skip or kind not in KINDS)
        except Exception as exc:
            self.metrics["errors"] += 1
            log.warning("Уведомления в личку: %s %s не поставлены в очередь (%s); повтор при следующем обновлении данных",
                        sk, kind, type(exc).__name__)
            return None
        if count:
            self.metrics["queued"] += count
            log.info("Уведомления в личку: %s %s — в очереди %d", sk, kind, count)
            self.event.set()
        return count or 0

    async def recover(self, snap: "MajorSnapshot") -> int:
        """1.4.1 (NOT-01): events claimed earlier whose notifications are not queued yet (an
        SQLite error, or the bot stopped between the claim and the queue). Called by the
        Announcer at every data update, so also after a restart. An event of another Major or
        older than ``PENDING_AGE`` is closed without rows: its messages would not be true any
        more. Returns how many notifications were queued."""
        try:
            pending = await self.ctx.db.pending_events()
        except Exception as exc:
            log.warning("Уведомления в личку: отложенные события не прочитаны (%s)", type(exc).__name__)
            return 0
        queued, now = 0, time.time()
        for event in pending:
            stale = event["major"] != snap.key or now - event["created_at"] > PENDING_AGE
            count = await self.fan_out(event["major"], event["stage"], event["kind"], skip=stale)
            if count is None:
                break                       # the queue still cannot be written: the rest waits too
            if stale:
                log.info("Уведомления в личку: событие %s %s устарело и закрыто без рассылки", event["stage"], event["kind"])
            queued += count
        return queued

    def wake(self) -> None:
        self.event.set()

    async def run(self) -> None:
        while True:
            self.event.clear()
            try:
                await self.drain()
                delay = await self._delay()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Уведомления в личку: ошибка рассылки, повтор через минуту")
                delay = 60.0
            if delay > 0:
                try:
                    await asyncio.wait_for(self.event.wait(), delay)
                except asyncio.TimeoutError:
                    pass

    async def _delay(self) -> float:
        now = time.time()
        if self.pause_until > now:
            return self.pause_until - now
        due = await self.ctx.db.next_notify_at()
        delay = 3600.0 if due is None else min(3600.0, max(0.0, due - now))
        if self._delivered:
            # Release v1.0 (BUG-81): the next try of a deletion that failed, not at once and not never.
            delay = min(delay, max(1.0, min(held["next"] for held in self._delivered.values()) - now))
        return delay

    async def drain(self) -> int:
        """Delivers every notification that is due now; returns how many were sent."""
        sent = 0
        self._standings = None
        await self._settle_sending()
        seen: set[tuple[str, str, str, int]] = set()   # 1.4.1: a row stuck in the queue is looked at once per drain
        while time.time() >= self.pause_until:
            rows = [r for r in await self.ctx.db.due_notify(int(time.time()), BATCH) if _key(r) not in seen]
            if not rows:
                break
            for row in rows:
                if time.time() < self.pause_until:
                    break
                seen.add(_key(row))
                if await self.deliver(row) == "sent":
                    sent += 1
                    await asyncio.sleep(self.interval)
        return sent

    async def _settle_sending(self) -> None:
        """Release v1.0 (BUG-07, BUG-81): rows taken for a send whose outcome was never written.
        Sends are made one at a time inside ``drain``, so at its start such a row is either one that
        Telegram accepted but the database would not delete (kept in ``_delivered``: its deletion is
        tried again when its pause is over), or one a stop of the bot interrupted during the send.
        The outcome of the latter is unknown: it is dropped and never sent again."""
        try:
            rows = await self.ctx.db.sending_notify()
        except Exception as exc:
            log.warning("Уведомления в личку: незавершённые отправки не прочитаны (%s)", type(exc).__name__)
            return
        now = time.time()
        for row in rows:
            held = self._delivered.get(_key(row))
            if held is not None:
                if now >= held["next"]:
                    await self._confirm(held["row"])
                continue
            try:
                await self.ctx.db.done_notify(row)
            except Exception as exc:
                log.warning("Уведомление в личку: прерванная отправка не закрыта (%s)", type(exc).__name__)
                continue
            self.metrics["uncertain"] += 1
            log.warning("Уведомление в личку: бот остановился во время отправки, исход неизвестен "
                        "(Telegram мог его принять); повторно не отправляется")

    async def deliver(self, row: dict[str, Any]) -> str:
        db = self.ctx.db
        if row["attempts"] >= ATTEMPTS:
            # A row whose last allowed try was taken by 1.4.1 (it kept the row queued during the send)
            # and never came back: its outcome is unknown, so it is dropped, not sent once more.
            await db.done_notify(row)
            self.metrics["uncertain"] += 1
            log.warning("Уведомление в личку: исход последней из %d попыток неизвестен; больше не отправляется", ATTEMPTS)
            return "dropped"
        try:
            message = await self.compose(row)
        except Exception:
            log.exception("Уведомление в личку не подготовлено")
            return await self._failed(row)
        if message is None or not await db.take_notify(row):
            # No longer true, or (1.4.1, NOT-03) changed while it was prepared: turned off or blocked.
            # 1.5.4 patch: a forecast made meanwhile no longer drops a reminder (it goes to everyone).
            await db.done_notify(row)
            self.metrics["skipped"] += 1
            return "skipped"
        taken = {**row, "attempts": row["attempts"] + 1}
        if not self._still_true(row):
            # Release v1.0 (BUG-61, BUG-62): the stage closed, or the owner turned this kind off,
            # while the message was prepared: checked once more right before the send.
            await db.done_notify(taken)
            self.metrics["skipped"] += 1
            return "skipped"
        generation = db.notify_generation(row["user_id"])     # Release v1.0 (BUG-74): the choice it is sent for
        text, markup, silent = message
        outcome = await self._send(row["user_id"], text, markup, silent)
        if outcome == "sent":
            self.metrics["sent"] += 1
            await self._confirm(taken)
        elif outcome == "blocked":
            # Off with reason «blocked» (this also clears the player's queue), unless the player
            # changed the choice while this message was on its way (Release v1.0, BUG-74).
            await db.set_notify(row["user_id"], False, "blocked", if_generation=generation)
            await db.done_notify(taken)
            self.metrics["blocked"] += 1
        elif outcome == "drop":
            await db.done_notify(taken)
            self.metrics["errors"] += 1
        elif outcome == "pause":
            await db.release_notify(row)        # a flood limit is not an attempt: the row goes back as it was
        elif outcome == "unknown":
            # Release v1.0 (BUG-07): Telegram may have accepted it. Not sent again: a message lost
            # rarely instead of a message received twice.
            await db.done_notify(taken)
            self.metrics["errors"] += 1
            self.metrics["uncertain"] += 1
            log.warning("Уведомление в личку: исход отправки неизвестен (Telegram мог его принять); "
                        "повторно не отправляется")
        else:                                   # "retry": Telegram surely did not get it
            return await self._failed(taken, counted=True)
        return outcome

    async def _confirm(self, row: dict[str, Any]) -> bool:
        """1.4.1 (NOT-02): deletes a row Telegram accepted. When the database refuses, the row is kept
        as delivered in memory: never sent again. Release v1.0 (BUG-81): the deletion is tried again
        after a pause that doubles each time (``CONFIRM_PAUSE`` … one hour); 1.4.1 tried it again at
        once, at every step of the sender, without a pause."""
        key = _key(row)
        try:
            await self.ctx.db.done_notify(row)
        except Exception as exc:
            held = self._delivered.get(key)
            pause = CONFIRM_PAUSE if held is None else min(3600.0, held["pause"] * 2)
            if held is None:
                self.metrics["unconfirmed"] += 1
                log.warning("Уведомление в личку доставлено, но не отмечено в базе (%s): повторно не отправляется, "
                            "отметка будет повторена", type(exc).__name__)
            self._delivered[key] = {"row": row, "pause": pause, "next": time.time() + pause}
            return False
        self._delivered.pop(key, None)
        return True

    async def _failed(self, row: dict[str, Any], *, counted: bool = False) -> str:
        """A send that surely did not reach the player (Telegram answered with an error, no
        connection could be made, or the message could not be prepared). ``counted``: this attempt
        was counted when the row was taken (``take_notify``); a message that could not even be
        prepared is counted here."""
        self.metrics["errors"] += 1
        made = row["attempts"] if counted else row["attempts"] + 1
        if made >= ATTEMPTS:
            await self.ctx.db.done_notify(row)
            log.warning("Уведомление в личку не доставлено после %d попыток", ATTEMPTS)
            return "dropped"
        await self.ctx.db.retry_notify(row, int(time.time()) + 60 * 2 ** (made - 1), count=not counted)
        return "retry"

    async def _send(self, uid: int, text: str, markup: Any, silent: bool) -> str:
        try:
            await self.ctx.bot.send_message(uid, text, reply_markup=markup, disable_notification=True if silent else None)
            return "sent"
        except TelegramRetryAfter as exc:
            # Telegram's flood limit is for the whole bot: wait for everyone, keep the row.
            self.pause_until = time.time() + float(getattr(exc, "retry_after", 1) or 1) + 0.5
            return "pause"
        except TelegramForbiddenError:
            return "blocked"
        except TelegramBadRequest as exc:
            reason = str(exc).lower()
            if "<tg-emoji" in text and "emoji" in reason:
                return await self._send(uid, plain(text), markup, silent)
            if "chat not found" in reason:
                return "blocked"
            log.warning("Уведомление в личку не принято Telegram (%s)", type(exc).__name__)
            return "drop"
        except TelegramNetworkError as exc:
            return "retry" if _not_sent(exc) else "unknown"     # Release v1.0 (BUG-07)
        except (asyncio.TimeoutError, OSError):
            return "unknown"        # the request may have reached Telegram
        except TelegramAPIError:
            return "retry"          # Telegram answered with an error: not delivered

    def _still_true(self, row: dict[str, Any]) -> bool:
        return still_true(self.ctx, row["major"], row["stage"], row["kind"], row["created_at"], time.time())

    async def _steam_failed(self, major: str, sk: str, uid: int) -> bool:
        steam = getattr(self.ctx, "steam", None)
        if not steam or not getattr(steam, "queue", None):
            return False
        rows = await self.ctx.db._q(UNCHECKED_IMPORT + " AND j.user_id=? LIMIT 1", (major, sk, uid))
        return bool(rows)

    async def _standing(self, uid: int) -> dict[str, int] | None:
        if self._standings is None:
            from . import rating
            try:
                board = await rating.board_for(self.ctx).get()
            except Exception:
                log.warning("Уведомления в личку: общий рейтинг не посчитан, место не указано")
                board = None
            self._standings = {"board": board}
        board = self._standings["board"]
        if board is None or not board.ready("tournament"):
            return None
        place = board.places.get("tournament", {}).get(uid)
        if not place:
            return None
        return {"place": place, "total": len(board.lists.get("tournament", [])), "points": board.points.get(uid, 0),
                "passes": board.passes.get(uid, 0), "pass_total": board.pass_total}

    async def compose(self, row: dict[str, Any]) -> tuple[str, Any, bool] | None:
        """The message for one queued row, or None when it is no longer true."""
        ctx = self.ctx
        snap = ctx.snapshot
        now = time.time()
        sk, kind, uid = row["stage"], row["kind"], int(row["user_id"])
        if not self._still_true(row):
            return None
        if not (await ctx.db.get_notify(uid))["on"]:
            return None
        stage = snap.stages[sk]
        threshold = ctx.cfg.pass_threshold
        if kind in ("open", "remind"):
            has = await ctx.db.get_picks(snap.key, sk, uid) is not None
            if kind == "remind":
                if not stage.lock_at:
                    return None
                return (remind_text(stage, ctx.tz, now, has),
                        app_button(ctx, "Открыть Pick’em" if has else "Сделать прогноз"), False)
            return (open_text(snap, stage, ctx.tz, threshold, has),
                    app_button(ctx, "Открыть Pick’em" if has else "Сделать прогноз"), False)
        picks = (await ctx.db.get_member_picks(snap.key, [uid], sk)).get(sk, {}).get(uid)
        if not picks:
            return None
        from .team_icons import cached
        icons = cached(ctx, "direct", stage)
        warning = await self._steam_failed(snap.key, sk, uid)
        if kind == "lock":
            return lock_text(stage, picks, icons, warning), app_button(ctx, "Открыть Pick’em"), True
        standing = await self._standing(uid)
        return (finish_text(snap, stage, picks, threshold, icons, standing, warning),
                app_button(ctx, "Открыть Pick’em"), False)
