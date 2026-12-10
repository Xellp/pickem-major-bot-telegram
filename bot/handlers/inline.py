"""Telegram InlineQuery router; selected cards are published by the user/client."""
from aiogram import Router
from aiogram.types import InlineQuery

router = Router(name="inline")


@router.inline_query()
async def answer_inline(query: InlineQuery, ctx):
    await ctx.inline_service.answer(query, ctx)
