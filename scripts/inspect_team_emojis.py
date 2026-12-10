"""Private operator tool. Lists real pack IDs; does NOT infer team mappings.
Run with BOT_TOKEN in environment (never command line). Review the pack visually
before assigning any ID to a team. No messages are sent and no assets downloaded.
"""
import asyncio
import json
import os
from aiogram import Bot

PACK = "LogosMapsTournamentsRaiz"

async def main():
    async with Bot(os.environ["BOT_TOKEN"]) as bot:
        pack = await bot.get_sticker_set(PACK)
        if pack.name.casefold()!=PACK.casefold():
            raise RuntimeError("Unexpected pack")
        rows = [{"custom_emoji_id":s.custom_emoji_id,"fallback":s.emoji}
                for s in pack.stickers if s.custom_emoji_id and str(s.type).split(".")[-1].lower()=="custom_emoji"]
        print(json.dumps({"pack":pack.name,"title":pack.title,"entries_for_manual_review":rows},ensure_ascii=False,indent=2))

if __name__=="__main__":
    asyncio.run(main())
