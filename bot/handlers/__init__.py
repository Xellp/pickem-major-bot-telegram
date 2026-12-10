from aiogram import Router

from . import admin, chat_picks, group, inline, private, steam_private


def setup_routers() -> list[Router]:
    # Порядок важен: админ-команды раньше остальных, у private.router есть «ловушка» для любых сообщений
    return [inline.router, admin.router, chat_picks.router, steam_private.router, private.router, group.router]
