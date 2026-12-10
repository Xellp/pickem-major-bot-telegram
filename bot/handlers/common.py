from __future__ import annotations

import logging
from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Message, User

log = logging.getLogger(__name__)


async def safe_edit(message: Any, text: str, reply_markup: Any = None) -> None:
    """edit_text, который не падает на «message is not modified» и старых сообщениях."""
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        err = str(exc).lower()
        if "not modified" in err:
            return
        if "can't be edited" in err or "not found" in err or "no text" in err:
            if isinstance(message, Message):
                await message.answer(text, reply_markup=reply_markup)
            return
        raise
    except AttributeError:  # InaccessibleMessage
        log.debug("Сообщение недоступно для редактирования")


def user_dict(user: User) -> dict[str, Any]:
    return {"id": user.id, "first_name": user.first_name, "last_name": user.last_name,
            "username": user.username}
