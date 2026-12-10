"""Личный чат с ботом."""
from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, Message

from .. import texts
from ..context import AppContext
from ..keyboards import MenuCb, NotifyCb, private_menu
from ..service import check_membership
from .chat_picks import start_flow
from .steam_private import render_menu as steam_menu

router = Router(name="private")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")


async def send_welcome(message: Message, ctx: AppContext, user_id: int) -> None:
    snap = ctx.snapshot
    user_picks = await ctx.db.get_user_picks(snap.key, user_id)
    await message.answer(
        texts.welcome_text(snap, user_picks, ctx.tz, bool(ctx.webapp_url)),
        reply_markup=private_menu(ctx),
    )


@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject, ctx: AppContext) -> None:
    payload = (command.args or "").strip()
    user_id = message.from_user.id
    if payload.startswith("p_"):
        from ..sharing import get_shared, card_text
        shared = await get_shared(ctx, payload[2:])
        # Explicit navigation, not a follow-up to publication.
        await message.answer(card_text(shared, formatted=True) if shared else "Прогноз недоступен или срок ссылки истёк.",
                             reply_markup=private_menu(ctx))
        return
    if payload == "group_help":
        # v1.3.1: the top button of the group_connect inline query leads here.
        # It must not open the personal Mini App as if it had group context.
        from ..inline_public import GROUP_HELP_TEXT
        await message.answer(GROUP_HELP_TEXT.format(bot=texts.esc(ctx.bot_username or "бот")),
                             reply_markup=private_menu(ctx))
        return
    if payload == "steam":
        text, markup = await steam_menu(ctx, user_id)
        await message.answer(text, reply_markup=markup)
        return
    from ..inline_public import VIEWS
    if payload == "inline_steam":
        text, markup = await steam_menu(ctx, user_id)
        await message.answer(text, reply_markup=markup)
        return
    if payload == "inline_rules":
        await cmd_rules(message, ctx)
        return
    if payload.startswith("inline_") and payload[7:] in VIEWS:
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
        view = payload[7:]
        url = ctx.webapp_link(view=view)
        if url:
            await message.answer("🎯 <b>Pick'em</b>\n\nОткройте нужный раздел.",
                                 reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                     InlineKeyboardButton(text="Открыть Pick'em", web_app=WebAppInfo(url=url))]]))
            return
        # No HTTPS: public text in private chat, never publish an article.
        from ..inline_public import public_cards
        diag = getattr(ctx.updater, "diagnostics", lambda: {"stale": True})()
        import time
        cards = public_cards(ctx.snapshot, ctx.tz, now=time.time(), stale=bool(diag["stale"] or not ctx.snapshot.updated_at), threshold=ctx.cfg.pass_threshold)
        card = next((c for c in cards if c.kind == view), None)
        if card:
            await message.answer(card.body, reply_markup=private_menu(ctx))
            return
    # t.me/<бот>?start=g<chat_id> — пришёл по кнопке из беседы
    # 1.5.4 (fourth audit, FD-03): only «g», one optional «-» and ASCII digits; «g²» and «g--5» passed
    # isdigit() and int() raised ValueError, so the bot did not answer at all.
    if re.fullmatch(r"g-?[0-9]{1,20}", payload):
        chat_id = int(payload[1:])
        if await ctx.db.get_chat(chat_id):
            if await check_membership(ctx, chat_id, user_id) is True:
                await ctx.db.link_member(chat_id, user_id)
    await send_welcome(message, ctx, user_id)


@router.message(Command("pickem", "menu"))
async def cmd_pickem(message: Message, ctx: AppContext) -> None:
    await send_welcome(message, ctx, message.from_user.id)


@router.message(Command("mypicks"))
async def cmd_mypicks(message: Message, ctx: AppContext) -> None:
    snap = ctx.snapshot
    user_picks = await ctx.db.get_user_picks(snap.key, message.from_user.id)
    # Release v1.0 (BUG-63): a stage edited late is scored by its version before the deadline.
    ontime = await ctx.db.get_ontime_versions(snap.key, message.from_user.id)
    from ..team_icons import cached
    from ..service import safe_send
    await safe_send(ctx,message.chat.id,texts.my_picks_text(snap,user_picks,ctx.tz,ctx.cfg.pass_threshold,
                    registry=cached(ctx,"direct"),ontime=ontime),reply_markup=private_menu(ctx))


@router.message(Command("rules", "help"))
async def cmd_rules(message: Message, ctx: AppContext) -> None:
    text = texts.rules_text(ctx.snapshot, ctx.cfg.pass_threshold)
    text += ("\n\n<b>Команды</b>\n/pickem — меню\n/chatpick — пик кнопками в чате\n"
             "/mypicks — мои пики и результаты\n/steam — синхронизация с Pick'em в CS2\n"
             "/notify — уведомления о стадиях в личку\n/rules — правила")
    if ctx.is_admin(message.from_user.id):
        text += "\n\n<b>Админ</b>\n/status /refresh /setevent /lock /unlock /auto /reload"
    await message.answer(text)


@router.message(Command("notify"))
async def cmd_notify(message: Message, ctx: AppContext) -> None:
    """1.4.0 fix 10: stage notifications in this chat, the same switch as in the Mini App profile."""
    from ..private_notify import has_forecast, status_text, toggle_markup
    uid = message.from_user.id
    current = await ctx.db.get_notify(uid)
    await message.answer(status_text(ctx, current["on"], current["reason"], await has_forecast(ctx, uid)),
                         reply_markup=toggle_markup(current["on"]))


@router.callback_query(NotifyCb.filter())
async def cb_notify(call: CallbackQuery, callback_data: NotifyCb, ctx: AppContext) -> None:
    from aiogram.exceptions import TelegramBadRequest
    from ..private_notify import has_forecast, status_text, toggle_markup, turn_off, turn_on
    uid = call.from_user.id
    on = callback_data.act == "on"
    if on:
        await turn_on(ctx, uid, confirm=False)   # this message itself becomes the confirmation
    else:
        await turn_off(ctx, uid)
    text = status_text(ctx, on, None if on else "user", await has_forecast(ctx, uid))
    try:
        await call.message.edit_text(text, reply_markup=toggle_markup(on))
    except TelegramBadRequest:
        pass   # the same text: Telegram answers «message is not modified»
    await call.answer("Уведомления о стадиях включены" if on else "Уведомления о стадиях выключены")


@router.message(Command("chatpick"))
async def cmd_chatpick(message: Message, ctx: AppContext) -> None:
    await start_flow(ctx, message.from_user.id, message, edit=False)


@router.callback_query(MenuCb.filter(F.action == "mypicks"))
async def cb_mypicks(call: CallbackQuery, ctx: AppContext) -> None:
    snap = ctx.snapshot
    user_picks = await ctx.db.get_user_picks(snap.key, call.from_user.id)
    # Release v1.0 (BUG-63): a stage edited late is scored by its version before the deadline.
    ontime = await ctx.db.get_ontime_versions(snap.key, call.from_user.id)
    from ..team_icons import cached
    from ..service import safe_send
    await safe_send(ctx,call.message.chat.id,texts.my_picks_text(snap,user_picks,ctx.tz,ctx.cfg.pass_threshold,
                    registry=cached(ctx,"direct"),ontime=ontime))
    await call.answer()


@router.callback_query(MenuCb.filter(F.action == "rules"))
async def cb_rules(call: CallbackQuery, ctx: AppContext) -> None:
    await call.message.answer(texts.rules_text(ctx.snapshot, ctx.cfg.pass_threshold))
    await call.answer()


@router.callback_query(MenuCb.filter(F.action == "chatpick"))
async def cb_chatpick(call: CallbackQuery, ctx: AppContext) -> None:
    await start_flow(ctx, call.from_user.id, call.message, edit=False)
    await call.answer()


@router.message(F.web_app_data)
async def on_web_app_data(message: Message, ctx: AppContext) -> None:
    # Mini App шлёт пики через API, этот хендлер — на всякий случай
    await send_welcome(message, ctx, message.from_user.id)


@router.message()
async def fallback(message: Message, ctx: AppContext) -> None:
    await send_welcome(message, ctx, message.from_user.id)
