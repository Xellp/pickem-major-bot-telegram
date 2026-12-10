"""Бизнес-логика, общая для бота и Mini App: сохранение пиков, участники чатов,
безопасная отправка сообщений."""
from __future__ import annotations

import asyncio
import contextvars
import heapq
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import perf, texts
from .scoring import PickConflict, PickError, leaderboard, validate

if TYPE_CHECKING:  # pragma: no cover
    from .context import AppContext

try:
    from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramForbiddenError,
                                    TelegramMigrateToChat, TelegramNetworkError, TelegramRetryAfter,
                                    TelegramServerError)
except ImportError:  # pragma: no cover - позволяет тестировать без aiogram
    class TelegramAPIError(Exception):
        pass

    class TelegramNetworkError(TelegramAPIError):
        pass

    class TelegramServerError(TelegramAPIError):
        pass

    class TelegramBadRequest(TelegramAPIError):
        pass

    class TelegramForbiddenError(TelegramAPIError):
        pass

    class TelegramRetryAfter(TelegramAPIError):
        retry_after = 1

    class TelegramMigrateToChat(TelegramAPIError):
        migrate_to_chat_id = 0

log = logging.getLogger(__name__)

MEMBER_RECHECK = 6 * 3600   # как часто перепроверять членство через getChatMember
# Release v1.0 (BUG-28): how long stored positive evidence alone opens a chat's forecasts to the player
# (confirmed_member); older evidence is checked with Telegram first.
MEMBER_FRESH = 3600
# Сколько проверок getChatMember за один расчёт и общий бюджет в секунду: bot/perf.py
# (PERF_MEMBER_CHECKS_PER_CALL, PERF_MEMBER_CHECKS_PER_SEC, PERF_MEMBER_CHECK_CONCURRENCY).

# ссылки на фоновые задачи, чтобы их не собрал сборщик мусора
_background: set[asyncio.Task] = set()


def run_background(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


# Release v1.0 (BUG-11): why the last ``safe_send`` of the running task gave up, for the group
# sender (bot/group_notify.py): ("network", 0) no answer from Telegram (a network error, a timeout,
# a server error); ("flood", seconds) the flood limit; ("gone", 0) the bot cannot write to the chat;
# ("rejected", 0) Telegram refused the message. None after a delivery.
SEND_FAILURE: contextvars.ContextVar[tuple[str, float] | None] = contextvars.ContextVar("send_failure", default=None)


def _failure(exc: BaseException) -> tuple[str, float]:
    if isinstance(exc, TelegramRetryAfter):
        return "flood", float(getattr(exc, "retry_after", 1) or 1) + 0.5
    if isinstance(exc, (TelegramNetworkError, TelegramServerError)):
        return "network", 0.0
    if isinstance(exc, TelegramForbiddenError):
        return "gone", 0.0
    return "rejected", 0.0


async def safe_send(ctx: "AppContext", chat_id: int, text: str, reply_markup: Any = None,
                    disable_notification: bool | None = None, *, attempts: int = 3) -> Any:
    """send_message, который не роняет бота. Возвращает Message или None.

    ``reply_markup`` may be a function of the chat id: the keyboard is then made for the chat the
    message actually goes to. Release v1.0 (BUG-77): after a group became a supergroup the message
    went to the new id with the keyboard of the old one, and «Открыть Pick'em» led to a chat the
    bot no longer knows. Release v1.0 (N1): moving to the new id is not an attempt; with one
    attempt (quiet mode) the message used to stop at the move and never reached the supergroup.
    Release v1.0 (BUG-11): why it gave up is left in ``SEND_FAILURE``."""
    tries = 0
    moves = 0
    SEND_FAILURE.set(None)
    while True:
        markup = reply_markup(chat_id) if callable(reply_markup) else reply_markup
        try:
            return await ctx.bot.send_message(chat_id, text, reply_markup=markup,
                                              disable_notification=disable_notification)
        except TelegramRetryAfter as exc:
            tries += 1
            delay = float(getattr(exc, "retry_after", 1)) + 0.5
            if tries >= attempts or delay > 30:
                SEND_FAILURE.set(("flood", delay))
                return None
            await asyncio.sleep(delay)
        except TelegramMigrateToChat as exc:
            new_id = exc.migrate_to_chat_id
            moves += 1
            if not new_id or new_id == chat_id or moves > 2:
                log.warning("Беседа перешла в супергруппу, но новый ID не подошёл; сообщение не отправлено")
                SEND_FAILURE.set(("rejected", 0.0))
                return None
            result = await ctx.db.migrate_chat(chat_id, new_id)
            from .admin_web import journal_migration   # 1.4.1 ADM-01: every merge is journaled
            await journal_migration(ctx, 0, chat_id, new_id, result, "send")
            chat_id = new_id
        except TelegramForbiddenError as exc:
            if chat_id < 0:
                await ctx.db.set_chat_active(chat_id, False)
            SEND_FAILURE.set(_failure(exc))
            return None
        except TelegramBadRequest as exc:
            if "<tg-emoji" in text and "emoji" in str(exc).lower():
                from .team_icons import plain
                try:
                    return await ctx.bot.send_message(chat_id, plain(text), reply_markup=markup,
                                                      disable_notification=disable_notification)
                except TelegramAPIError as again:
                    SEND_FAILURE.set(_failure(again))
                    return None
            if "chat not found" in str(exc).lower() and chat_id < 0:
                await ctx.db.set_chat_active(chat_id, False)
                SEND_FAILURE.set(("gone", 0.0))
            else:
                SEND_FAILURE.set(("rejected", 0.0))
            log.warning("Не удалось отправить сообщение Telegram")
            return None
        except TelegramAPIError as exc:
            log.warning("Ошибка Telegram при отправке сообщения")
            SEND_FAILURE.set(_failure(exc))
            return None


async def check_membership(ctx: "AppContext", chat_id: int, user_id: int) -> bool | None:
    """True/False — состоит ли пользователь в чате; None — проверить нельзя."""
    try:
        member = await ctx.bot.get_chat_member(chat_id, user_id)
    except TelegramBadRequest as exc:
        text = str(exc).lower()
        if "user not found" in text or "participant_id_invalid" in text or "member not found" in text:
            return False
        return None
    except TelegramAPIError:
        return None
    status = str(getattr(member, "status", ""))
    status = status.split(".")[-1].lower()
    if status in ("creator", "administrator", "member"):
        return True
    if status == "restricted":
        return bool(getattr(member, "is_member", False))
    return False


async def confirmed_member(ctx: "AppContext", chat_id: int, uid: int) -> bool:
    """Access check for requester: fresh observed membership or explicit positive Telegram check.

    Release v1.0 (BUG-28): the player's own access to a chat's forecasts trusts stored positive
    evidence (seen in the chat, or Telegram's «member») for MEMBER_FRESH (an hour), then asks
    Telegram again. Before, six hours: a leave the bot missed (no service message) kept the access
    that long. A stored «not a member» stands for MEMBER_RECHECK as before; a return to the chat is
    seen. When Telegram cannot answer, positive evidence younger than MEMBER_RECHECK still counts,
    as it did before. Release v1.0 (BUG-40): the answer is written only when no leave or newer check
    was stored while the question was in flight (db.record_member_check)."""
    now = time.time()
    cached = await ctx.db.get_member_check(chat_id, uid)
    linked = await ctx.db.get_chat_member_time(chat_id, uid)
    if linked < ctx.db.member_trust_since: linked=0
    if cached and now - cached[0] < MEMBER_RECHECK and cached[0] > linked:
        if not cached[1]:
            return False
        positive = cached[0]
    else:
        positive = linked if linked and now - linked < MEMBER_RECHECK else 0
    if positive and now - positive < MEMBER_FRESH:
        return True
    asked = int(now)
    result = await check_membership(ctx, chat_id, uid)
    if result is None:
        # 1.5.1 (FA-07, Xel's A02, A02b): Telegram did not answer; what was stored while the question was
        # in flight comes first: a leave (or a «not a member») recorded meanwhile is a refusal. Before, the
        # evidence read before the question still let a player who had just left see the chat's forecasts.
        again = await ctx.db.get_member_check(chat_id, uid)
        if again is not None and again[0] >= asked and not again[1]:
            return False
        return bool(positive)
    return await ctx.db.record_member_check(chat_id, uid, result, asked)


def _evidence(check: tuple[int, bool] | None, seen: int, now: float, trust: int) -> bool | None:
    """Stored membership evidence of one user: True/False, or None when it is missing or old."""
    if seen < trust:
        seen = 0
    if check and now - check[0] < MEMBER_RECHECK and check[0] > seen:
        return check[1]
    if seen and now - seen < MEMBER_RECHECK:
        return True
    return None


def _first_unknown(candidates: Any, need: int, skip: Any, after: int = 0) -> list[int]:
    """The `need` smallest candidate ids above `after` that `skip` does not reject, then (when
    there are fewer) the smallest ones from the start (Release v1.0, BUG-117: the checks go round
    instead of always starting from the smallest id). Candidates from db.get_pick_user_ids() keep
    their ascending order, so the walk stops early: it passes only ids the chat already has
    evidence for, never every player."""
    ordered = getattr(candidates, "ordered", None)
    if ordered is None:
        return _after((u for u in candidates if not skip(u)), after, need)
    out: list[int] = []
    head: list[int] = []           # ids up to `after`: taken only when the walk comes round
    for uid in ordered():
        if skip(uid):
            continue
        if uid > after:
            out.append(uid)
            if len(out) >= need:
                break
        elif len(head) < need:
            head.append(uid)
    return out + head[:need - len(out)]


def _after(ids: Any, after: int, need: int) -> list[int]:
    """Release v1.0 (BUG-117): the `need` smallest of `ids` above `after`, then from the smallest."""
    ids = list(ids)
    order = heapq.nsmallest(need, (u for u in ids if u > after))
    if len(order) < need:
        order += heapq.nsmallest(need - len(order), (u for u in ids if u <= after))
    return order


# Release v1.0 (BUG-117): how many chats keep the place where their membership discovery goes on
# (Database.member_rounds: per chat, the last id checked among the stale and among the unknown
# candidates; the next discovery starts after it). In memory only.
ROUNDS_KEEP = 4096


async def chat_participants(ctx: "AppContext", chat_id: int, candidates: Any, discover: bool = True,
                            exclude: Any = frozenset()) -> set[int]:
    """Participants of a chat among `candidates` (minus `exclude`).

    Stored evidence answers first: the user was seen in the chat (chat_members) or Telegram
    answered getChatMember (member_checks), both trusted for MEMBER_RECHECK. Players who have
    forecasts but never wrote in the chat are discovered through getChatMember: with `discover`,
    up to perf.MEMBER_CHECKS_PER_CALL unknown candidates (those seen in the chat earlier first,
    then by id) within a process-wide budget, a few at a time. discover=False never calls the
    Bot API. 1.4.0 fix 4: the work follows the chat's stored evidence, not the number of players."""
    linked = await ctx.db.get_chat_member_times(chat_id)
    cached = await ctx.db.get_member_checks(chat_id)
    now = time.time()
    trust = ctx.db.member_trust_since
    few = len(candidates) <= len(linked) + len(cached)
    pool = candidates if few else linked.keys() | cached.keys()
    result: set[int] = set()
    known: set[int] = set()        # answered by stored evidence
    stale: list[int] = []          # seen in the chat, evidence too old: checked first
    unseen: list[int] = []         # never seen in the chat (collected only when candidates are few)
    for uid in pool:
        if uid in exclude or (not few and uid not in candidates):
            continue
        status = _evidence(cached.get(uid), linked.get(uid, 0), now, trust)
        if status is not None:
            known.add(uid)
            if status:
                result.add(uid)
        elif uid in linked:
            stale.append(uid)
        elif few:
            unseen.append(uid)
    limit = perf.MEMBER_CHECKS_PER_CALL if discover else 0
    if limit <= 0:
        return result
    # Release v1.0 (BUG-117): each list is walked from where the previous discovery in this chat
    # stopped. Before, always from the smallest id: when the first PERF_MEMBER_CHECKS_PER_CALL players
    # kept failing (5-minute negative cache), the same ones were asked again on every later open and
    # nobody after them was ever checked.
    rounds = getattr(ctx.db, "member_rounds", None)
    if rounds is None:
        rounds = OrderedDict()     # a database object without it: every discovery starts from the smallest id
    last_stale, last_unseen = rounds.get(chat_id, (0, 0))
    order = _after(stale, last_stale, limit)
    stale_order = len(order)
    if len(order) < limit:
        need = limit - len(order)
        order += _after(unseen, last_unseen, need) if few else _first_unknown(
            candidates, need, lambda u: u in linked or u in known or u in exclude, last_unseen)
    todo = []
    for uid in order:
        if not perf.MEMBER_CHECKS.take():
            break
        todo.append(uid)
    if not todo:
        return result
    taken_stale, taken_unseen = todo[:stale_order], todo[stale_order:]
    rounds[chat_id] = (taken_stale[-1] if taken_stale else last_stale,
                       taken_unseen[-1] if taken_unseen else last_unseen)
    rounds.move_to_end(chat_id)
    while len(rounds) > ROUNDS_KEEP:
        rounds.popitem(last=False)
    gate = asyncio.Semaphore(perf.MEMBER_CHECK_CONCURRENCY)

    async def one(uid: int) -> None:
        asked = int(time.time())
        async with gate:
            is_member = await check_membership(ctx, chat_id, uid)
        if is_member is None:
            # Negative authorization cache for 5 min (not proof of nonmembership).
            await ctx.db.set_member_check(chat_id, uid, False, checked_at=int(now)-MEMBER_RECHECK+300)
            return
        # Release v1.0 (BUG-40): a leave written while the question was in flight stands.
        if await ctx.db.record_member_check(chat_id, uid, is_member, asked):
            result.add(uid)
    await asyncio.gather(*(one(uid) for uid in todo))
    return result


async def chat_stage_picks(ctx: "AppContext", chat_id: int, stage_key: str) -> tuple[dict[int, dict], dict[int, dict]]:
    snap = ctx.snapshot
    members = await chat_participants(ctx, chat_id, await ctx.db.get_pick_user_ids(snap.key, stage_key))
    picks = (await ctx.db.get_member_picks(snap.key, members, stage_key)).get(stage_key,{})
    return picks, await ctx.db.get_users(picks)


async def chat_leaderboard(ctx: "AppContext", chat_id: int | None) -> tuple[list[dict], dict[int, dict]]:
    snap = ctx.snapshot
    everyone = await ctx.db.get_pick_user_ids(snap.key)
    members = await chat_participants(ctx, chat_id, everyone) if chat_id is not None else everyone
    all_picks = await ctx.db.get_member_picks(snap.key,members) if chat_id is not None else await ctx.db.get_all_picks(snap.key)
    rows = leaderboard(snap, all_picks, members, ctx.cfg.pass_threshold)
    users = await ctx.db.get_users([r["user_id"] for r in rows])
    return rows, users


# Release v1.0 (BUG-88): what a save answers when the forecast is stored but the Steam step failed.
STEAM_STEP_FAILED = "не выполнено из-за ошибки на сервере, прогноз в боте сохранён. Повторите синхронизацию в профиле"


@dataclass
class SubmitResult:
    picks: dict[str, Any]
    is_new: bool
    steam: dict[str, Any] | None = None  # {"status": ..., "text": ...} — отправка в игру


async def submit_picks(ctx: "AppContext", user: dict[str, Any], stage_key: str, raw: Any,
                       notify_private: bool = True, expected_revision: int | None = None,
                       profile_at: int | None = None, receipt: tuple | None = None) -> SubmitResult:
    """Проверяет и сохраняет пики (и отправляет их в игру, если привязан Steam).
    Бросает PickError с понятным текстом. ``profile_at``: when Telegram showed ``user`` (the Mini
    App session's auth_date; Release v1.0, BUG-73); default now."""
    snap = ctx.snapshot
    stage = snap.stages.get(stage_key)
    if stage is None:
        raise PickError("Неизвестная стадия")
    # v1.3.1: one central intake predicate (manual OPEN/LOCK + official window).
    if not stage.accepting():
        raise PickError(f"Приём пиков на {stage.title} закрыт")
    late = stage.is_late()
    picks = validate(stage, raw)
    uid = int(user["id"])
    await ctx.db.upsert_user(uid, user.get("first_name"), user.get("last_name"), user.get("username"), at=profile_at)
    def guard():
        # Re-evaluated inside the SQLite transaction: deadline crossing or an
        # admin LOCK between request and commit rejects the save.
        current = ctx.snapshot
        active = current.stages.get(stage_key)
        if current.key != snap.key or ctx.cfg.key != snap.key or active is None or not active.accepting():
            raise PickError("Мажор изменился или приём пиков закрыт")
        if active.is_late() != late:
            raise PickConflict("Статус приёма изменился. Обновите данные и сохраните снова.")
        validate(active, picks)
    steam=getattr(ctx,"steam",None)
    queue=getattr(steam,"queue",None)
    is_new, changed = await ctx.db.save_picks(snap.key, stage_key, uid, picks, guard=guard, details=True,
        steam_outbox=bool(queue and not late and steam.can_push(stage)), expected_revision=expected_revision,
        late=late, receipt=receipt)                                  # 1.5.1 (FA-12)
    if not changed:
        return SubmitResult(picks=picks,is_new=False)
    log.info("Пики сохранены: stage=%s new=%s late=%s", stage_key, is_new, late)
    # Release v1.0 (BUG-88): the forecast is stored. The steps after the write (Steam, the message
    # in the private chat, the notes in groups) can fail without turning the answer into «not
    # saved»: before, any error here gave the Mini App a 500, and «Сохранить» again with the same
    # draft was a revision conflict. Each failure is logged; a failed Steam step is reported.
    steam_result = None
    steam = getattr(ctx, "steam", None)
    try:
        if late:
            # Manual local reopening never pushes to Steam after the official close.
            if steam is not None and steam.enabled:
                steam_result = {"status": "expired", "text": "Сохранено в боте как поздний прогноз; в Steam приём закрыт"}
        elif steam is not None and steam.enabled:
            if queue and not steam.can_push(stage):
                link=await steam.get_link(uid)
                if link and link.get("autosync"): steam_result={"status":"expired","text":"Сохранено в боте; отправка Steam закрыта"}
            else:
                steam_result = await steam.push_after_save(uid, stage_key)
    except Exception as exc:
        log.error("Прогноз сохранён, шаг Steam не выполнен (%s)", type(exc).__name__)
        steam_result = {"status": "error", "text": STEAM_STEP_FAILED}
    try:
        if notify_private:
            from .team_icons import cached
            text = texts.picks_saved_text(snap, stage, picks, ctx.tz,cached(ctx,"direct",stage))
            if late:
                text += "\n🕓 Поздний прогноз: приём открыт администратором вручную. Не влияет на зачёт и рейтинг."
            if steam_result:
                text += f"\n🎮 Steam: {texts.esc(steam_result.get('text') or '')}"
            await safe_send(ctx, uid, text)
        if late:
            pass  # no group notification for late local forecasts
        elif is_new and ctx.settings.pick_notifications:
            run_background(_notify_chats_about_pick(ctx, uid, user, stage_key, snap))   # Release v1.0 (BUG-136)
        elif is_new and ctx.settings.group_message_mode != "classic":
            ctx.quiet_metrics["suppressed_picks"] += 1
    except Exception as exc:
        log.error("Прогноз сохранён, уведомление о нём не отправлено (%s)", type(exc).__name__)
    return SubmitResult(picks=picks, is_new=is_new, steam=steam_result)


async def _notify_chats_about_pick(ctx: "AppContext", uid: int, user: dict[str, Any], stage_key: str,
                                   snap: Any = None) -> None:
    """«Иван сделал Pick'em» in the player's chats, sent in the background after the save.

    Release v1.0 (BUG-136): the note is made from the snapshot the forecast was saved with
    (``snap``), not from the snapshot of the moment the background task runs: when the owner
    switched to the next Major in between, the stage and the count came from the new Major
    («в чате уже 0»). A note about a Major that is no longer the bot's Major is not sent at all.
    Release v1.0 (BUG-118): the count is of players whose forecast counts (on time); a player
    with only a late forecast (a manual reopening after the deadline) is not counted."""
    try:
        if snap is None:
            snap = ctx.snapshot
        if ctx.snapshot.key != snap.key:
            log.info("Уведомление о прогнозе не отправлено: мажор сменился после сохранения")
            return
        stage = snap.stages[stage_key]
        name = texts.user_name(user, uid)
        from .cleanup import KIND_PICKNOTE, send_tracked  # локальные импорты: нужен aiogram
        from .keyboards import group_pick_button

        for chat_id in await ctx.db.get_user_chat_ids(uid):
            members = await ctx.db.get_chat_member_ids(chat_id)
            done = await ctx.db.count_ontime_players(snap.key, stage_key, members)
            await send_tracked(ctx, chat_id, texts.announce_pick_text(name, stage, done), KIND_PICKNOTE,
                               reply_markup=lambda cid: group_pick_button(ctx, cid), disable_notification=True,
                               replace_same=True)
            await asyncio.sleep(0.1)
    except Exception:  # уведомление не критично
        log.exception("Не удалось уведомить чаты о новом пике")
