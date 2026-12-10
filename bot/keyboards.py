"""Клавиатуры и callback-данные."""
from __future__ import annotations

from typing import TYPE_CHECKING

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder


if TYPE_CHECKING:  # pragma: no cover
    from .context import AppContext


class GroupView(CallbackData, prefix="gv"):
    stage: str
    view: str  # u — по игрокам, t — по командам, top — таблица


class MenuCb(CallbackData, prefix="mn"):
    action: str


class PickCb(CallbackData, prefix="pk"):
    act: str
    stage: str
    v: int = -1
    # Release v1.0 (BUG-49, BUG-79): the step the button was drawn for and the number of its draft
    # (editor message), so a press in an older message or for another step is refused.
    s: int = -1
    d: int = 0


class SteamCb(CallbackData, prefix="st"):
    act: str          # menu | sync | pull | push | auto | unlink
    stage: str = "-"


class NotifyCb(CallbackData, prefix="nt"):
    act: str          # on | off — stage notifications in the private chat (1.4.0 fix 10)


def private_menu(ctx: "AppContext") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    url = ctx.webapp_link()
    if url:
        kb.row(InlineKeyboardButton(text="🎯 Открыть Pick'em", web_app=WebAppInfo(url=url)))
    if getattr(ctx, "inline_enabled", False):
        kb.row(InlineKeyboardButton(text="Вызвать в беседе", switch_inline_query=""))
    kb.row(InlineKeyboardButton(text="⌨️ Пик в чате", callback_data=MenuCb(action="chatpick").pack()))
    kb.row(
        InlineKeyboardButton(text="📋 Мои пики", callback_data=MenuCb(action="mypicks").pack()),
        InlineKeyboardButton(text="📖 Правила", callback_data=MenuCb(action="rules").pack()),
    )
    if ctx.steam is not None and ctx.steam.enabled:
        kb.row(InlineKeyboardButton(text="🎮 Синхронизация со Steam", callback_data=SteamCb(act="menu").pack()))
    return kb.as_markup()


def webapp_only(ctx: "AppContext") -> InlineKeyboardMarkup | None:
    url = ctx.webapp_link()
    if not url:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎯 Открыть Pick'em", web_app=WebAppInfo(url=url))
    ]])


def group_open_button(ctx: "AppContext", chat_id: int) -> InlineKeyboardButton | None:
    """Кнопка в беседе: Mini App прямо в беседе (если настроено) или переход в личку с ботом."""
    app_link = ctx.group_app_link(chat_id)
    if app_link:
        return InlineKeyboardButton(text="Открыть Pick'em", url=app_link)
    link = ctx.deep_link(f"g{chat_id}")
    if link:
        return InlineKeyboardButton(text="Открыть Pick'em", url=link)
    return None


def group_pick_button(ctx: "AppContext", chat_id: int) -> InlineKeyboardMarkup | None:
    button = group_open_button(ctx, chat_id)
    if button is None:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def group_view_keyboard(ctx: "AppContext", chat_id: int, stage_key: str, view: str) -> InlineKeyboardMarkup | None:
    return group_pick_button(ctx, chat_id)

