"""Привязка Steam и синхронизация пиков с игрой — в личке с ботом."""
from __future__ import annotations

import logging
import time
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .. import texts
from ..config import STAGE_KEYS, STAGE_SHORT
from ..context import AppContext
from ..keyboards import SteamCb, webapp_only
from ..steam import (CODE_RE, CONFLICT, KEPT, SteamError, extract_code, import_locked, looks_like_profile_link,
                     parse_steam_input)
from ..intake import official_open
from .common import safe_edit, user_dict

log = logging.getLogger(__name__)

router = Router(name="steam_private")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")

PENDING_TTL = 900  # сколько ждём ссылку на профиль после кода
# Release v1.0 (BUG-130, BUG-135): a button of a menu sent earlier that no longer fits the player's link.
STALE_UNLINK_TEXT = ("Это меню устарело: привязка Steam с тех пор изменилась. Проверьте её ниже "
                     "и при необходимости нажмите «🔌 Отвязать» ещё раз.")
STALE_AUTO_TEXT = "Это меню устарело. Проверьте автосинхронизацию ниже и нажмите кнопку ещё раз."
# Release v1.0 hotfix (Xel 2026-12-08): the code came alone, the bot asks for the link to the profile (one text for
# /steam and for a code sent without the command; the second one had no example before).
CODE_GOT_TEXT = ("Код получил. Теперь пришлите ссылку на свой профиль Steam "
                 "(например, https://steamcommunity.com/id/ваш_ник).")


def remember_code(ctx, uid, code):
    _pending_codes=ctx.steam.pending_codes
    now=time.time()
    for user,(_,ts) in list(_pending_codes.items()):
        if now-ts>PENDING_TTL: _pending_codes.pop(user,None)
    if len(_pending_codes)>=1024 and uid not in _pending_codes:
        _pending_codes.pop(next(iter(_pending_codes)))
    _pending_codes[uid]=(code,now)


def status_keyboard(ctx: AppContext, state: dict[str, Any], mark: str = "-") -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    report = (state.get("report") or {}).get("stages") or {}
    for key in STAGE_KEYS:
        if (report.get(key) or {}).get("status") == KEPT:
            stage = ctx.snapshot.stages.get(key)
            if stage is not None and import_locked(stage):
                continue            # Release v1.0 (BUG-137): the owner locked intake, the import waits
            if stage is not None and not official_open(stage):
                # Release v1.0 (Xel 2026-12-04): after the close the bot's forecast that does not match the
                # game stays, «Взять из игры» would change nothing; «Синхронизировать» still imports a
                # forecast of the game when the bot has none.
                continue
            kb.row(InlineKeyboardButton(text=f"⬇️ {STAGE_SHORT[key]}: взять из игры",
                                        callback_data=SteamCb(act="pull", stage=key).pack()))
        elif (report.get(key) or {}).get("status") in (CONFLICT,"failed","cancelled","error","expired") and ctx.snapshot.stages[key].is_open():
            kb.row(
                InlineKeyboardButton(text=f"⬇️ {STAGE_SHORT[key]}: взять из игры",
                                     callback_data=SteamCb(act="pull", stage=key).pack()),
                InlineKeyboardButton(text=f"⬆️ {STAGE_SHORT[key]}: отправить в игру",
                                     callback_data=SteamCb(act="push", stage=key).pack()),
            )
    kb.row(InlineKeyboardButton(text="🔄 Синхронизировать", callback_data=SteamCb(act="sync").pack()))
    # Release v1.0: the buttons carry what they were made for, in SteamCb.stage (the callback format stays,
    # so menus sent before still unpack). BUG-135: the autosync button sets the value it offers («on» /
    # «off»), a press in an older menu no longer undoes a press in a newer one. BUG-130: «🔌 Отвязать»
    # carries the mark of the link its menu shows (SteamSync.link_mark) and removes only that link.
    kb.row(
        InlineKeyboardButton(text=("✅ Автосинхр. вкл" if state.get("autosync") else "⏸ Автосинхр. выкл"),
                             callback_data=SteamCb(act="auto", stage="off" if state.get("autosync") else "on").pack()),
        InlineKeyboardButton(text="🔌 Отвязать", callback_data=SteamCb(act="unlink", stage=mark).pack()),
    )
    url = ctx.webapp_link()
    if url:
        kb.row(InlineKeyboardButton(text="🎯 Открыть Pick'em", web_app=WebAppInfo(url=url)))
    return kb.as_markup()


async def render_menu(ctx: AppContext, uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
    steam = ctx.steam
    if steam is None or not steam.enabled:
        return ("🎮 Синхронизация со Steam пока не настроена: владелец бота должен указать "
                "STEAM_API_KEY в .env (см. README).", None)
    # Release v1.0 (BUG-130): the mark is read before the state: a link changed in between makes the
    # menu's «Отвязать» refuse, never remove a link the menu does not show.
    mark = await steam.link_mark(uid)
    state = await steam.user_state(uid)
    if not state.get("linked"):
        return texts.steam_intro_text(ctx.snapshot, state["help_url"]), webapp_only(ctx)
    return texts.steam_status_text(ctx.snapshot, state, ctx.tz), status_keyboard(ctx, state, mark)


async def do_link(message: Message, ctx: AppContext, steam_text: str, code: str) -> None:
    wait = await message.answer("⏳ Проверяю код в Steam…")
    try:
        await ctx.steam.link(user_dict(message.from_user), steam_text, code)
    except SteamError as exc:
        await safe_edit(wait, f"❌ {texts.esc(exc)}")
        return
    ctx.steam.pending_codes.pop(message.from_user.id, None)
    text, markup = await render_menu(ctx, message.from_user.id)
    await safe_edit(wait, "✅ Готово!\n\n" + text, markup)


@router.message(Command("steam"))
async def cmd_steam(message: Message, command: CommandObject, ctx: AppContext) -> None:
    args = (command.args or "").strip()
    if args and ctx.steam is not None and ctx.steam.enabled:
        code = extract_code(args)
        if not code:
            await message.answer("Не вижу код вида <code>XXXX-XXXXX-XXXX</code>. Пример:\n"
                                 "<code>/steam https://steamcommunity.com/id/ваш_ник ABCD-EFGHI-JKLM</code>")
            return
        rest = CODE_RE.sub(" ", args).strip()
        if not rest:
            remember_code(ctx,message.from_user.id,code)
            await message.answer(CODE_GOT_TEXT)
            return
        await do_link(message, ctx, rest, code)
        return
    text, markup = await render_menu(ctx, message.from_user.id)
    await message.answer(text, reply_markup=markup)


def has_code(message: Message) -> bool:
    return bool(message.text and CODE_RE.search(message.text))


@router.message(has_code)
async def on_code(message: Message, ctx: AppContext) -> None:
    """Код Steam прислан без команды."""
    if ctx.steam is None or not ctx.steam.enabled:
        await message.answer("Синхронизация со Steam не настроена владельцем бота.")
        return
    code = extract_code(message.text or "")
    rest = CODE_RE.sub(" ", message.text or "").strip()
    if rest and any(parse_steam_input(part)[0] or looks_like_profile_link(part) for part in rest.split()):
        await do_link(message, ctx, rest, code or "")
        return
    remember_code(ctx,message.from_user.id,code or "")
    await message.answer(CODE_GOT_TEXT)


def has_profile_link(message: Message) -> bool:
    """Release v1.0 hotfix (Xel 2026-12-08): a link to a profile in any case of the address, or a quick invite of
    Steam; before, only «steamcommunity.com/» in small letters reached on_profile."""
    return bool(message.text and looks_like_profile_link(message.text))


@router.message(has_profile_link)
async def on_profile(message: Message, ctx: AppContext) -> None:
    pending = ctx.steam.pending_codes.get(message.from_user.id) if ctx.steam else None
    if not pending or time.time() - pending[1] > PENDING_TTL or ctx.steam is None:
        if ctx.steam: ctx.steam.pending_codes.pop(message.from_user.id,None)
        text, markup = await render_menu(ctx, message.from_user.id)
        await message.answer(text, reply_markup=markup)
        return
    await do_link(message, ctx, message.text or "", pending[0])


@router.callback_query(SteamCb.filter())
async def on_steam_cb(call: CallbackQuery, callback_data: SteamCb, ctx: AppContext) -> None:
    uid = call.from_user.id
    steam = ctx.steam
    act = callback_data.act
    if steam is None or not steam.enabled:
        await call.answer("Steam не настроен", show_alert=True)
        return
    await call.answer("⏳" if act in ("sync", "pull", "push") else None)
    error = None
    try:
        if act == "sync":
            await steam.request_sync(uid, "auto")
        elif act in ("pull", "push") and callback_data.stage in STAGE_KEYS:
            await steam.request_sync(uid, act, callback_data.stage)
        elif act == "auto":
            link = await steam.get_link(uid)
            if link and callback_data.stage in ("on", "off"):
                await steam.set_autosync(uid, callback_data.stage == "on")     # Release v1.0 (BUG-135)
            elif link:
                error = STALE_AUTO_TEXT     # a menu sent before Release v1.0: its button does not say which value
        elif act == "unlink":
            # Release v1.0 (BUG-130): an old menu's button refuses when the link changed since that menu.
            if not await steam.unlink(uid, callback_data.stage) and await steam.get_link(uid):
                error = STALE_UNLINK_TEXT
    except SteamError as exc:
        error = str(exc)
    text, markup = await render_menu(ctx, uid)
    if error:
        text = f"❌ {texts.esc(error)}\n\n{text}"
    await safe_edit(call.message, text, markup)
