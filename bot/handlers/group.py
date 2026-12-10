"""Беседы: кто какие команды выбрал, таблица, учёт участников.

В беседе на виду остаётся только последняя команда и ответ бота на неё
(см. bot/cleanup.py). Личный чат с ботом это не затрагивает.
"""
from __future__ import annotations

import logging
from contextlib import suppress

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

from .. import texts
from ..cleanup import KIND_NOTICE, reply_clean, send_tracked
from ..context import AppContext
from ..keyboards import GroupView, group_pick_button
from ..service import chat_leaderboard, chat_stage_picks
from ..steam import extract_code
from .common import safe_edit

log = logging.getLogger(__name__)

GROUP_TYPES = {"group", "supergroup"}

router = Router(name="group")
router.message.filter(F.chat.type.in_(GROUP_TYPES), F.via_bot == None)  # noqa: E711
router.callback_query.filter(F.message.chat.type.in_(GROUP_TYPES))


async def render_view(ctx: AppContext, chat_id: int, stage_key: str, view: str) -> str:
    snap = ctx.snapshot
    stage = snap.stages.get(stage_key) or snap.stages[snap.current_stage_key()]
    if view == "top":
        rows, users = await chat_leaderboard(ctx, chat_id)
        return texts.leaderboard_text(snap, rows, users)
    picks, users = await chat_stage_picks(ctx, chat_id, stage.key)
    if view == "t":
        return texts.group_teams_text(snap, stage, picks, users, ctx.tz, ctx.settings.show_picks_before_lock)
    return texts.group_users_text(snap, stage, picks, users, ctx.tz, ctx.cfg.pass_threshold,
                                  ctx.settings.show_picks_before_lock)


async def show(message: Message, ctx: AppContext, view: str) -> None:
    await reply_clean(ctx, message, "🎯 <b>Pick'em</b>\n\nПрогнозы, матчи и рейтинг беседы.",
                      group_pick_button(ctx, message.chat.id), coalesce=True)


@router.message(Command("pickem", "picks", "start"))
async def cmd_pickem(message: Message, ctx: AppContext) -> None:
    await show(message, ctx, "u")


@router.message(Command("teams"))
async def cmd_teams(message: Message, ctx: AppContext) -> None:
    await show(message, ctx, "t")


@router.message(Command("top", "leaderboard"))
async def cmd_top(message: Message, ctx: AppContext) -> None:
    await show(message, ctx, "top")


@router.message(Command("rules", "help"))
async def cmd_rules(message: Message, ctx: AppContext) -> None:
    await show(message, ctx, "u")


@router.message(Command("steam"))
async def cmd_steam_in_group(message: Message, ctx: AppContext) -> None:
    # Код Steam — секрет: в беседе его сразу убираем и зовём в личку
    leaked = bool(extract_code(message.text or ""))
    removed = False
    if leaked and ctx.settings.group_cleanup:
        with suppress(TelegramAPIError):
            removed = bool(await message.delete())
    markup = group_pick_button(ctx, message.chat.id)
    text = "🎮 Привязка Steam — только в личке с ботом, код никому не показывайте."
    if leaked:
        text = ("⚠️ Сообщение с кодом Steam удалено. " if removed else "⚠️ Код мог быть раскрыт. ") + text + " Лучше создайте новый код."
    await reply_clean(ctx, message, text, markup)


@router.callback_query(GroupView.filter())
async def cb_view(call: CallbackQuery, callback_data: GroupView, ctx: AppContext) -> None:
    chat_id = call.message.chat.id
    await safe_edit(call.message, "🎯 <b>Pick'em</b>\n\nПрогнозы, матчи и рейтинг беседы.",
                    group_pick_button(ctx, chat_id))
    await call.answer()


@router.message(F.new_chat_members)
async def on_new_members(message: Message, ctx: AppContext) -> None:
    for member in message.new_chat_members or []:
        if not member.is_bot:
            await ctx.db.upsert_user(member.id, member.first_name, member.last_name, member.username)
            await ctx.db.link_member(message.chat.id, member.id)


@router.message(F.left_chat_member)
async def on_left_member(message: Message, ctx: AppContext) -> None:
    member = message.left_chat_member
    if member and not member.is_bot:
        await ctx.db.unlink_member(message.chat.id, member.id)


@router.message(F.migrate_to_chat_id)
async def on_migrate(message: Message, ctx: AppContext) -> None:
    result = await ctx.db.migrate_chat(message.chat.id, message.migrate_to_chat_id)
    from ..admin_web import journal_migration      # 1.4.1 ADM-01: every merge is journaled
    await journal_migration(ctx, 0, message.chat.id, message.migrate_to_chat_id, result, "message")


@router.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated, ctx: AppContext) -> None:
    chat = event.chat
    if chat.type not in GROUP_TYPES:
        return
    new_status = str(event.new_chat_member.status).split(".")[-1].lower()
    old_status = str(event.old_chat_member.status).split(".")[-1].lower()
    if new_status in ("member", "administrator", "creator"):
        await ctx.db.upsert_chat(chat.id, chat.title, chat.type, active=True)
        if old_status in ("left", "kicked"):
            log.info("Бота добавили в группу")
            from ..compact import block, short
            welcome = block("🎯 Pick'em", [short(ctx.snapshot.name, 60), "Прогнозы и итоги беседы."])
            await send_tracked(ctx, chat.id, welcome, KIND_NOTICE,   # Release v1.0 (BUG-77): the keyboard
                               reply_markup=lambda cid: group_pick_button(ctx, cid))   # of the chat it goes to
    elif new_status in ("left", "kicked"):
        log.info("Бота удалили из группы")
        await ctx.db.set_chat_active(chat.id, False)
        await ctx.db.clear_group_msgs(chat.id)
