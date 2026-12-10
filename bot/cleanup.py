"""Чистка беседы.

На виду остаются только последняя команда участника и ответ бота на неё.
Когда кто-то вызывает новую команду, бот удаляет:
  • свои прошлые ответы на команды;
  • свои уведомления («открыт приём», «Иван сделал пик», напоминания);
  • прошлые команды участников (нужны права администратора «Удаление сообщений»).
Итоги стадий не удаляются (CLEANUP_RESULTS=true — удалять и их).
Личный чат с ботом не трогаем.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import time
import weakref
from typing import TYPE_CHECKING, Any, Iterable

from .service import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, safe_send

try:
    from aiogram.exceptions import TelegramNetworkError, TelegramServerError
except ImportError:  # pragma: no cover - позволяет тестировать без aiogram
    class TelegramNetworkError(TelegramAPIError):
        pass

    class TelegramServerError(TelegramAPIError):
        pass

# Release v1.0 (BUG-52): a delete refused for a while (429, network, Telegram's own error): the
# messages stay tracked and the next cleanup tries again.
TRANSIENT = (TelegramRetryAfter, TelegramNetworkError, TelegramServerError)

if TYPE_CHECKING:  # pragma: no cover
    from .context import AppContext

log = logging.getLogger(__name__)

KIND_CMD = "cmd"            # команда участника
KIND_BOT = "bot"            # ответ бота на команду
KIND_NOTICE = "notice"      # уведомления: приветствие, старт приёма, напоминание
KIND_PICKNOTE = "picknote"  # «Иван сделал Pick'em»
KIND_RESULT = "result"      # пики на старте стадии, итоги, чемпион

DELETE_WINDOW = 47 * 3600   # Telegram разрешает удалять сообщения не старше 48 часов

# Release v1.0 (BUG-102): a chat's lock lives while a send or cleanup of that chat holds or waits
# for it, then goes; before, one lock per chat stayed in memory from the start of the bot.
_locks: "weakref.WeakValueDictionary[int, asyncio.Lock]" = weakref.WeakValueDictionary()
_recent_replies = OrderedDict()
MAX_RECENT_REPLIES = 2048
COALESCE_SECONDS = 4



def chat_lock(chat_id: int) -> asyncio.Lock:
    lock = _locks.get(chat_id)
    if lock is None:
        lock = _locks[chat_id] = asyncio.Lock()
    return lock


def _mid(message: Any) -> int | None:
    value = getattr(message, "message_id", message)
    try:
        mid = int(value) if value else 0
        return mid if mid > 0 else None
    except (TypeError, ValueError):
        return None


def _chat_id(message: Any, default: int) -> int:
    chat = getattr(message, "chat", None)
    return getattr(chat, "id", default) or default


# Release v1.0 (BUG-72): select_for_cleanup without a topic: every topic of the chat, as before.
ANY_TOPIC: Any = object()


def topic_of(message: Any) -> int | None:
    """Release v1.0 (BUG-72): the forum topic of a group message; None in the General topic and in
    ordinary groups (a reply thread there also has message_thread_id, but is not a topic)."""
    if getattr(message, "is_topic_message", None) is not True:
        return None
    value = getattr(message, "message_thread_id", None)
    return value if isinstance(value, int) and value > 0 else None


def select_for_cleanup(rows: list[dict[str, Any]], keep: set[int], delete_results: bool,
                       now: float, kinds: set[str] | None = None,
                       topic: Any = ANY_TOPIC) -> tuple[list[int], list[int], list[int]]:
    """Что удалить. Возвращает (сообщения бота, команды участников, что забыть в базе).

    Release v1.0 (BUG-72): with ``topic`` the commands and the replies to them are taken only from
    that forum topic (None: the General topic or an ordinary group); notices and results are the
    chat's own and go from any topic, as before. Before, a command in one topic removed the
    commands and replies of every other topic."""
    if kinds is None:
        kinds = {KIND_CMD, KIND_BOT, KIND_NOTICE, KIND_PICKNOTE}
        if delete_results:
            kinds.add(KIND_RESULT)
    bot_ids: list[int] = []
    user_ids: list[int] = []
    forget: list[int] = []
    for row in rows:
        mid = int(row["message_id"])
        if mid <= 0 or mid in keep or row["kind"] not in kinds:
            continue
        if topic is not ANY_TOPIC and row["kind"] in (KIND_CMD, KIND_BOT) and row.get("topic") != topic:
            continue  # команда или ответ из другой темы форума
        forget.append(mid)
        if now - float(row["created_at"]) > DELETE_WINDOW:
            continue  # слишком старое — Telegram не даст удалить, просто забываем
        (user_ids if row["kind"] == KIND_CMD else bot_ids).append(mid)
    return bot_ids, user_ids, forget


async def delete_messages(ctx: "AppContext", chat_id: int, ids: list[int]) -> tuple[list[int], bool]:
    """Удаляет сообщения. Возвращает (с какими покончено, был ли отказ из-за прав).

    Release v1.0 (BUG-52): «покончено» — удалены или не удалятся никогда (их уже нет, нет прав,
    Telegram отказал). При 429 и временной ошибке сети или Telegram остальные в ответ не входят:
    их помнит база, и следующая чистка попробует снова. Раньше бот забывал все выбранные."""
    if not ids:
        return [], False
    bot = ctx.bot
    done: list[int] = []
    rest = list(ids)
    batch = getattr(bot, "delete_messages", None)
    if batch is not None:
        try:
            while rest:
                await batch(chat_id, rest[:100])
                done += rest[:100]
                rest = rest[100:]
            return done, False
        except TRANSIENT:
            return done, False
        except TelegramForbiddenError:
            return done + rest, True
        except TelegramAPIError:  # что-то нельзя удалить — пробуем по одному
            log.debug("deleteMessages: переход к поштучному удалению")
    no_rights = False
    for i, mid in enumerate(rest):
        try:
            await bot.delete_message(chat_id, mid)
        except TRANSIENT:
            return done, no_rights
        except TelegramForbiddenError:
            return done + rest[i:], True
        except TelegramBadRequest as exc:
            text = str(exc).lower()
            if "can't be deleted" in text or "not enough rights" in text or "have no rights" in text:
                no_rights = True
        except TelegramAPIError:
            pass
        done.append(mid)
    return done, no_rights


async def _delete_and_forget(ctx: "AppContext", chat_id: int, bot_ids: list[int], user_ids: list[int],
                             forget: list[int]) -> bool:
    """Release v1.0 (BUG-52): deletes, then forgets what was selected except the messages a delete
    left for later (429, a network or Telegram error). Returns whether the rights were missing."""
    done, _ = await delete_messages(ctx, chat_id, bot_ids)
    no_rights = False
    if len(done) == len(bot_ids):        # a rate limit or an error for the bot's messages stops here
        done_users, no_rights = await delete_messages(ctx, chat_id, user_ids)
        done = done + done_users
    kept = set(bot_ids).union(user_ids).difference(done)
    await ctx.db.forget_group_msgs(chat_id, [mid for mid in forget if mid not in kept])
    return no_rights


async def track(ctx: "AppContext", chat_id: int, message: Any, kind: str) -> None:
    if getattr(message, "via_bot", None) is not None:
        return
    mid = _mid(message)
    if mid:
        topic = topic_of(message)
        if topic is None:
            await ctx.db.track_group_msg(chat_id, mid, kind)
        else:  # Release v1.0 (BUG-72): the forum topic is kept with the message
            await ctx.db.track_group_msg(chat_id, mid, kind, topic)


async def cleanup(ctx: "AppContext", chat_id: int, keep: Iterable[int] = (), topic: Any = ANY_TOPIC) -> None:
    if not ctx.settings.group_cleanup:
        return
    rows = await ctx.db.get_group_msgs(chat_id)
    bot_ids, user_ids, forget = select_for_cleanup(rows, set(keep), ctx.settings.cleanup_results, time.time(),
                                                   topic=topic)
    no_rights = await _delete_and_forget(ctx, chat_id, bot_ids, user_ids, forget)
    if no_rights:
        await _rights_hint(ctx, chat_id)


async def _rights_hint(ctx: "AppContext", chat_id: int) -> None:
    if ctx.settings.group_message_mode != "classic":
        return
    key = f"hint_rights:{chat_id}"
    if await ctx.db.get_setting(key):
        return
    await ctx.db.set_setting(key, "1")
    msg = await safe_send(
        ctx, chat_id,
        "ℹ️ Чтобы я убирал и команды участников, сделайте меня администратором "
        "с правом «Удаление сообщений». Свои сообщения я убираю и без этого.",
        disable_notification=True,
    )
    if msg is not None:
        await track(ctx, _chat_id(msg, chat_id), msg, KIND_NOTICE)


async def reply_clean(ctx: "AppContext", message: Any, text: str, reply_markup: Any = None, *, coalesce: bool = False) -> Any:
    """Ответ на команду в беседе: новый ответ остаётся, прошлые удаляются."""
    chat_id = message.chat.id
    topic = topic_of(message)      # Release v1.0 (BUG-72): commands and replies of this topic only
    async with chat_lock(chat_id):
        user = getattr(message, "from_user", None)
        command = (getattr(message, "text", "") or "").split(maxsplit=1)
        key = (getattr(user, "id", None), getattr(message, "message_thread_id", None),
               command[0].casefold() if command else "")
        eligible = coalesce and ctx.settings.group_message_mode != "classic" and key[0] is not None and key[2]
        previous = _recent_replies.get(chat_id) if eligible else None
        now = time.monotonic()
        if previous and previous[0] == key and previous[1] + COALESCE_SECONDS >= now:
            mid = previous[2]
            # Never edit/delete an inferred message. Reuse only a reply tracked by this bot.
            tracked = await ctx.db.get_group_msgs(chat_id) if ctx.settings.group_cleanup else []
            if not ctx.settings.group_cleanup or any(r["kind"] == KIND_BOT and r["message_id"] == mid for r in tracked):
                await track(ctx, chat_id, message, KIND_CMD)
                await cleanup(ctx, chat_id, keep={_mid(message) or 0, mid}, topic=topic)
                return None
        sent = await message.answer(text, reply_markup=reply_markup)
        _recent_replies.pop(chat_id, None)
        if eligible and _mid(sent):
            _recent_replies[chat_id] = (key, now, _mid(sent))
            while len(_recent_replies) > MAX_RECENT_REPLIES:
                _recent_replies.popitem(last=False)
        await track(ctx, chat_id, message, KIND_CMD)
        await track(ctx, chat_id, sent, KIND_BOT)
        await cleanup(ctx, chat_id, keep={_mid(message) or 0, _mid(sent) or 0}, topic=topic)
    return sent


async def send_tracked(ctx: "AppContext", chat_id: int, text: str, kind: str, reply_markup: Any = None,
                       disable_notification: bool | None = None, replace_same: bool = False, *, single_attempt: bool = False) -> Any:
    """Сообщение бота в беседу с учётом для чистки.

    replace_same=True — убрать прошлые сообщения того же вида (например,
    предыдущее «Иван сделал Pick'em»), чтобы уведомления не копились.
    """
    async with chat_lock(chat_id):
        msg = await safe_send(ctx, chat_id, text, reply_markup=reply_markup,
                              disable_notification=disable_notification, attempts=1 if single_attempt else 3)
        if msg is None:
            return None
        real_chat = _chat_id(msg, chat_id)
        await track(ctx, real_chat, msg, kind)
        if replace_same and ctx.settings.group_cleanup:
            rows = await ctx.db.get_group_msgs(real_chat)
            bot_ids, _, forget = select_for_cleanup(rows, {_mid(msg) or 0}, False, time.time(), kinds={kind})
            await _delete_and_forget(ctx, real_chat, bot_ids, [], forget)   # Release v1.0 (BUG-52)
        return msg
