"""Мидлварь: запоминаем пользователей, группы и участников групп."""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

log = logging.getLogger(__name__)


def event_time(event: Any) -> int | None:
    """1.5.1 (FA-06, Xel's A20): when Telegram says the event happened (the date of the message, of an
    edit, of a change of membership), None when it does not say (a button press is now)."""
    for name in ("message", "edited_message", "my_chat_member", "chat_member", "chat_join_request"):
        obj = getattr(event, name, None)
        if obj is None:
            continue
        date = getattr(obj, "edit_date", None) if name == "edited_message" else None
        date = date or getattr(obj, "date", None)
        try:
            return int(date.timestamp()) if hasattr(date, "timestamp") else (int(date) if date is not None else None)
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    return None


class TrackMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        # Inline queries and optional feedback never imply a real chat or membership.
        if any(getattr(event, k, None) is not None for k in ("inline_query", "chosen_inline_result")):
            return await handler(event, data)
        if getattr(getattr(event, "message", None), "via_bot", None) is not None:
            return await handler(event, data)
        ctx = data.get("ctx")
        user = data.get("event_from_user")
        chat = data.get("event_chat")
        if ctx is not None:
            try:
                if user is not None and not user.is_bot:
                    await ctx.db.upsert_user(user.id, user.first_name, user.last_name, user.username)
                if chat is not None and chat.type in ("group", "supergroup"):
                    # Release v1.0 (BUG-78): a late update from a group that became a supergroup
                    # registers neither the old group nor its sender (upsert_chat answers False).
                    registered = await ctx.db.upsert_chat(chat.id, chat.title, chat.type)
                    if registered is not False and user is not None and not user.is_bot:
                        await ctx.db.link_member(chat.id, user.id, seen_at=event_time(event))
            except Exception:
                log.exception("Ошибка в TrackMiddleware")
        return await handler(event, data)
